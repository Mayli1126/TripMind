"""金样测试的静态 fixtures：全部使用固定日期，保证 prompt 字节级可复现。

被 scripts/capture_golden_prompts.py（生成金样）与 tests/test_harness_context.py
（金样比对）共用。任何有意变更提示词时：改模板 → 重跑 capture 脚本 → 金样
diff 进 commit 并注明原因。
"""
from app.models.schemas import TripRequest
from app.services.day_pipeline_service import DayCapacity
from tests.test_revision_graph import _plan, _request


def golden_request() -> TripRequest:
    """静态日期的请求（test_revision_graph._request 的日期是动态的，不能用于金样）。"""
    return _request().model_copy(update={
        "start_date": "2026-12-20",
        "end_date": "2026-12-21",
    })


def golden_plan():
    return _plan()


def golden_capacity() -> DayCapacity:
    return DayCapacity(date="2026-12-20", day_index=0, available_minutes=480,
                       suggested_count_min=1, suggested_count_max=4, note="冬季日照短")


def golden_capacities() -> list[DayCapacity]:
    return [
        DayCapacity(date="2026-12-20", day_index=0, available_minutes=480,
                    suggested_count_min=1, suggested_count_max=4, note="冬季日照短"),
        DayCapacity(date="2026-12-21", day_index=1, available_minutes=520,
                    suggested_count_min=2, suggested_count_max=5),
    ]


GOLDEN_INSTRUCTION = "把第二天换成更休闲的海滨路线"
GOLDEN_SUMMARY = "用户上一轮说过想吃海鲜，偏好节奏慢的安排"
GOLDEN_ATTRACTIONS_CONTEXT = "- 故宫博物院（已核验坐标）\n- 南锣鼓巷（已核验坐标）"
GOLDEN_HOTELS_CONTEXT = "- 北京饭店（距故宫 1.2km）"
GOLDEN_PAYLOAD = {
    "city": "北京",
    "dates": ["2026-12-20", "2026-12-21"],
    "candidates": [
        {"candidate_id": "cand-0", "name": "故宫博物院", "user_choice": "required"},
        {"candidate_id": "cand-1", "name": "南锣鼓巷", "user_choice": "optional"},
    ],
    "capacities": [{"date": "2026-12-20", "available_minutes": 480}],
}
GOLDEN_EXAMPLE = {
    "input": {"city": "示例市", "candidates": [{"candidate_id": "EXAMPLE_1", "name": "示例景点"}]},
    "output": {"days": [{"date": "2026-12-01", "places": [{"candidate_id": "EXAMPLE_1", "duration_minutes": 90}]}]},
}
