"""Redis 断点续跑验收（需要真实 Redis Stack；不可用时明确跳过）。

为什么单独一个脚本：离线套件用 InMemorySaver，它直通对象、不做序列化；
生产是 RedisSaver + langchain serde，恢复出来是 `{"lc": 2, "type": "constructor"}`
包装，必须靠 `_unwrap_lc_deep` 逐层剥壳。这段路径离线测不到，
只能对着真 Redis 跑一次。

用法（后端目录）：
    PYTHONPATH=. python scripts/check_redis_resume.py

脚本只写入带 uuid 的独立 thread，结束时清理这些键，不碰其他数据。
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from unittest import mock

# 必须在导入 app.config 之前设置：get_settings 有进程级缓存
os.environ["REDIS_ENABLED"] = "true"
os.environ["MCP_WARMUP_ON_STARTUP"] = "false"
for _key in ("LLM_API_KEY", "OPENAI_API_KEY", "AMAP_API_KEY", "BAIDU_SEARCH_API_KEY"):
    os.environ[_key] = ""


def _redis_ready():
    import redis

    from app.config import get_settings

    url = get_settings().redis_url
    try:
        client = redis.Redis.from_url(url, decode_responses=True)
        client.ping()
        client.execute_command("FT._LIST")  # RedisSaver.setup() 需要 RediSearch
        return client, None
    except Exception as exc:  # noqa: BLE001 - 验收脚本只关心能不能跑
        return None, f"Redis/RediSearch 不可用（{url}）：{exc}"


def _cleanup(client, thread_ids):
    removed = 0
    for thread_id in thread_ids:
        for key in client.scan_iter(match=f"*{thread_id}*"):
            removed += client.delete(key)
    return removed


def main() -> int:
    client, reason = _redis_ready()
    if reason:
        print(f"SKIP: {reason}")
        print("      这是可跳过项：离线套件仍覆盖了图入口的分支选择。")
        return 0

    from app.graphs import planning_graph as pg
    from app.graphs.planning_graph import PlanningWaitingInput, run_planning_graph
    from app.services.trip_quality_service import trip_quality_service
    from tests.test_langgraph_stage_e import StubPlanner, _request

    class CountingPlanner(StubPlanner):
        def __init__(self):
            super().__init__()
            self.research_calls = 0
            self.fail_generation = 1

        def run_agent_safely(self, agent, query, label):
            self.research_calls += 1
            return super().run_agent_safely(agent, query, label)

        def query_transportation_context(self, request):
            self.research_calls += 1
            return super().query_transportation_context(request)

        def parse_response(self, response, request):
            if self.fail_generation:
                self.fail_generation -= 1
                raise RuntimeError("模拟第一次生成失败")
            return super().parse_response(response, request)

    failures = []
    thread_ids = [f"resume-check-{uuid.uuid4().hex}" for _ in range(3)]
    planner = CountingPlanner()
    patches = [
        mock.patch.object(pg, "_get_planner", return_value=planner),
        mock.patch.object(pg, "research_hotels", return_value=([], "酒店检索降级")),
        mock.patch.object(
            trip_quality_service, "finalize",
            side_effect=lambda plan, request, **kwargs: plan,
        ),
        mock.patch.object(
            trip_quality_service, "refine_overall_suggestions",
            side_effect=lambda plan, request, **kwargs: plan.overall_suggestions,
        ),
    ]
    for patch in patches:
        patch.start()
    pg.reset_compiled_graph()
    try:
        # 确认真的是 RedisSaver，而不是静默退化成无断点
        checkpointer = pg.get_checkpointer()
        if checkpointer is None:
            print("FAIL: get_checkpointer() 返回 None，RedisSaver 未初始化")
            return 1
        print(f"[1/3] Checkpointer = {type(checkpointer).__name__}")

        # --- 场景 A：生成失败 -> 重试续跑，不重跑研究 -------------------
        first = run_planning_graph(_request("经济型酒店"), None, job_id=thread_ids[0])
        research_after_first = planner.research_calls
        if not first.is_fallback:
            failures.append("场景A：第一次失败后没有走降级参考计划")
        if not research_after_first:
            failures.append("场景A：第一次没有执行研究分支，用例前提不成立")

        second = run_planning_graph(_request("经济型酒店"), None, job_id=thread_ids[0], recover=True)
        if second.is_fallback:
            failures.append("场景A：重试后仍是降级计划，断点没有被正确还原")
        if planner.research_calls != research_after_first:
            failures.append(
                f"场景A：重试重跑了研究（{research_after_first} -> {planner.research_calls}）"
            )
        print(
            f"[2/3] 失败重试续跑：研究调用 {research_after_first} -> {planner.research_calls}，"
            f"fallback {first.is_fallback} -> {second.is_fallback}"
        )

        # --- 场景 B：预算中断 -> resume，验证嵌套模型剥壳 ---------------
        try:
            run_planning_graph(_request("豪华酒店"), None, job_id=thread_ids[1])
            failures.append("场景B：超预算没有触发 confirm 中断")
            question = None
        except PlanningWaitingInput as exc:
            question = exc.question
            state = pg.get_planning_graph().get_state(
                {"configurable": {"thread_id": thread_ids[1]}}
            )
            stored = [
                getattr(item, "value", None)
                for task in state.tasks for item in getattr(task, "interrupts", ())
            ]
            if stored:
                print(f"[B] 断点问题可对账：与本次一致={stored[0] == question}")
            else:
                # RedisSaver 0.2.1 不把 interrupt 挂回 task.interrupts，
                # 因此 expected_question 对账在本路径上跳过（选项级校验仍在 resume 接口）。
                print("[B] 提示：断点未回传 task.interrupts，本次跳过 expected_question 对账")
            print(f"[B] next={state.next} tasks={len(state.tasks)}")
            print(f"[B] 已暂停等待确认：{str(question.get('question'))[:48]}…")

        if question is not None:
            try:
                resumed = run_planning_graph(
                    _request("豪华酒店"), None, job_id=thread_ids[1],
                    resume_value="keep", recover=True, expected_question=question,
                )
            except PlanningWaitingInput:
                failures.append("场景B：resume 后再次中断（expected_question 对账未命中）")
                resumed = None
            budget = resumed.budget if resumed is not None else None
            if budget is None:
                failures.append("场景B：恢复后预算为空（嵌套模型没被还原）")
            else:
                # 这两条是 _unwrap_lc_deep 的关键验收：lc 包装没剥干净时
                # budget 会退化成全默认值（total=0 / over_budget=False）
                if budget.total != 2000:
                    failures.append(f"场景B：恢复后 total={budget.total}，期望 2000")
                if not budget.over_budget:
                    failures.append("场景B：恢复后 over_budget=False，预算语义丢失")
            print(
                f"[B] resume 后 total={budget.total if budget else 'None'}，"
                f"over_budget={budget.over_budget if budget else 'None'}"
            )

        # --- 场景 C：过期卡片被拒（真 Redis 的 WATCH 事务） --------------
        from fastapi import HTTPException

        from app.infrastructure import redis_client
        from app.services.job_admission import ADMISSION_KEY

        stale_job = thread_ids[2]
        job_key = f"trip:job:{stale_job}"
        client.hset(job_key, mapping={
            "status": "waiting_input",
            "waiting_input": json.dumps({
                "type": "budget_confirm", "question_id": "current-card",
                "question": "是否降级？", "options": [{"value": "keep", "label": "保留"}],
            }, ensure_ascii=False),
            "request": json.dumps({"city": "北京", "travel_days": 1}, ensure_ascii=False),
            "metrics": "{}",
            "admission_until": str(time.time() + 600),
        })
        client.hset(ADMISSION_KEY, stale_job, "1")
        try:
            redis_client.resume_job(stale_job, "keep", "old-card")
            failures.append("场景C：过期卡片没有被拒绝")
        except HTTPException as exc:
            state = client.hgetall(job_key)
            if exc.status_code != 409:
                failures.append(f"场景C：拒绝码是 {exc.status_code}，期望 409")
            if state.get("status") != "waiting_input":
                failures.append("场景C：被拒之后任务状态被改动了")
            print(f"[C] 旧卡片被拒：{exc.status_code} {exc.detail}（状态仍为 {state.get('status')}）")
        finally:
            client.hdel(ADMISSION_KEY, stale_job)
            client.delete(job_key)
    finally:
        for patch in patches:
            patch.stop()
        pg.reset_compiled_graph()
        try:
            removed = _cleanup(client, thread_ids)
            print(f"清理：删除 {removed} 个验收键")
        except Exception as exc:  # noqa: BLE001
            print(f"警告：清理失败 {exc}（thread 前缀 {thread_ids}）")

    if failures:
        print("\nFAIL:")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("\nPASS: RedisSaver 断点续跑与嵌套模型还原均正常")
    return 0


if __name__ == "__main__":
    sys.exit(main())
