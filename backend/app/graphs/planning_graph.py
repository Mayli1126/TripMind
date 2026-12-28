"""PlanningGraph：共享规划内核（产品化计划 8.1 节）。

当前流程：
- 地点、天气、酒店并行研究；仅兼容非目的地模式时查询跨城信息；
- 优先生成每日骨架并用地图资料填充，失败时保留完整 JSON 降级路径；
- 路线与预算确认通过 checkpointer 暂停/恢复；
- 质量服务统一收尾，任务层负责配额、队列与状态通知。
"""

from __future__ import annotations

import os
import threading
from typing import Any, Callable, Optional
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..agents.trip_planner_agent import MultiAgentTripPlanner, get_trip_planner_agent
from ..models.schemas import TripPlan, TripRequest
from ..services.candidate_pool_service import apply_candidates_to_plan, render_candidates_for_prompt
from ..services.day_pipeline_service import (
    DayPipelineError,
    build_day_capacities,
    materialize_skeleton,
    parse_skeleton,
)
from ..harness import ActVerifier, ContextBuilder, RecoveryAction, RecoveryPolicy

_context = ContextBuilder()
from ..services.trip_quality_service import trip_quality_service
from ..services.hotel_research_service import research_hotels, hotels_digest, bind_hotels_to_plan
from ..services.tourism_research_service import (
    TourismResearchError, bind_researched_request, enforce_researched_plan, research_tourism,
)
from ..infrastructure.applog import get_logger
from .state import PLANNING_STATE_SCHEMA_VERSION, PlanningState

# 局部修复专用客户端：受约束的结构化小任务（只动 editable 天、加备用候选），
# 优先 flash 级快模型（LLM_PATCH_MODEL，比主模型快数倍）；未配置回退主模型。进程级缓存。
_repair_llm: Any = None
_repair_llm_lock = threading.Lock()


def _get_repair_llm() -> Any:
    global _repair_llm
    with _repair_llm_lock:
        if _repair_llm is None:
            model = (os.getenv("LLM_PATCH_MODEL") or "").strip()
            if model:
                from ..infrastructure.llm_client import LLMClient

                _repair_llm = LLMClient(model=model, temperature=0.2, max_tokens=4000, purpose="repair")
            else:
                from ..services.llm_service import get_llm

                _repair_llm = get_llm("repair")
        return _repair_llm

logger = get_logger(__name__)

ProgressCallback = Optional[Callable[..., None]]

_planning_graph = None
_checkpointer = None
_checkpointer_initialized = False
_checkpointer_lock = threading.Lock()

# 住宿档次降级顺序：index 越大越豪华；已是最低档返回 None
_ACCOMMODATION_TIERS = [
    "经济型酒店",
    "民宿",
    "舒适型酒店",
    "高档型酒店",
    "豪华型酒店",
    "豪华酒店",
]


class PlanningWaitingInput(Exception):
    """规划图触发 interrupt，等待用户确认。question 为 interrupt 载荷。"""

    def __init__(self, question: Optional[dict[str, Any]] = None) -> None:
        self.question = question or {}
        super().__init__("规划任务等待用户确认")


class CheckpointIncompatibleError(RuntimeError):
    """存量断点的 schema_version 与当前图结构不兼容。"""


def _is_checkpoint_compatible(checkpoint: Any) -> tuple[bool, str]:
    """校验 checkpoint.values.schema_version 是否匹配当前图版本。

    平滑升级策略（expand-and-contract）：
    - 空断点视为兼容；
    - 缺失 schema_version 视为版本号上线前的 legacy 存量断点，允许平滑继续
      （避免首次发版时把正在确认/已完成的存量任务整批作废）；
    - 一旦显式写入了 schema_version，则必须与当前 PLANNING_STATE_SCHEMA_VERSION 相等。
    """
    if not checkpoint or not getattr(checkpoint, "values", None):
        return True, ""
    if "schema_version" not in checkpoint.values:
        return True, ""
    found = checkpoint.values.get("schema_version")
    if found is None:
        return True, ""
    if found != PLANNING_STATE_SCHEMA_VERSION:
        return False, f"schema_v{found}!=v{PLANNING_STATE_SCHEMA_VERSION}"
    return True, ""


def _get_planner() -> MultiAgentTripPlanner:
    # 运行时解析，保证测试替身（monkeypatch get_trip_planner_agent）继续生效。
    return get_trip_planner_agent()


def _callback_from_config(config: RunnableConfig) -> ProgressCallback:
    if not config:
        return None
    return (config.get("configurable") or {}).get("progress_callback")


def _unwrap_lc_deep(value: Any) -> Any:
    """递归剥掉 langchain serde 的 lc constructor 包装。

    RedisSaver 恢复时不还原模型：存储形如
    {"lc": 2, "type": "constructor", "id": [...], "kwargs": {...}}，
    且**嵌套模型**（如 plan.kwargs.budget）同样是 lc 包装——只剥外层会让
    内层模型从残缺 dict 构造出全默认值（踩过：over_budget 变 False 导致
    降级逻辑被跳过）。因此必须逐层剥到纯业务字段。
    """
    if isinstance(value, dict):
        if (
            value.get("lc")
            and value.get("type") == "constructor"
            and isinstance(value.get("kwargs"), dict)
        ):
            return _unwrap_lc_deep(value["kwargs"])
        return {key: _unwrap_lc_deep(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_unwrap_lc_deep(item) for item in value]
    return value


def _as_request(value: Any) -> TripRequest:
    """真实 Checkpointer（RedisSaver）序列化后 pydantic 模型以 lc 包装 dict 存储，
    resume 恢复时不会自动还原为模型；内存 saver 直通对象。此守卫统一还原。"""
    value = _unwrap_lc_deep(value)
    if isinstance(value, dict):
        return TripRequest.model_validate(value)
    return value


def _as_plan(value: Any) -> Optional[TripPlan]:
    value = _unwrap_lc_deep(value)
    if isinstance(value, dict):
        return TripPlan.model_validate(value)
    return value


def get_checkpointer():
    """Redis 启用且可用时返回 RedisSaver（已建 RediSearch 索引），否则 None。

    结果进程级缓存一次：无论成败都不重复 setup（索引创建幂等但成本高）。
    锁 + 双检：setup 耗时数秒，无锁时并发首请求会拿到 None 并把
    "无 checkpointer 的图"永久缓存，interrupt 功能静默失效直到重启。
    """
    global _checkpointer, _checkpointer_initialized
    if _checkpointer_initialized:
        return _checkpointer
    with _checkpointer_lock:
        if _checkpointer_initialized:
            return _checkpointer
        try:
            from ..config import get_settings
            from ..infrastructure import redis_client

            settings = get_settings()
            if not settings.redis_enabled:
                _checkpointer = None
            elif not redis_client.redis_available():
                _checkpointer = None
            else:
                from langgraph.checkpoint.redis import RedisSaver

                # 债 1：checkpoint 键默认永不过期，任务记录却 24h 就过期，
                # 过期后连"这个断点属于哪个任务"都查不到，Redis 内存单向上涨。
                # 这里给所有断点键配 3 天 TTL（写入时生效；取 3 天是为了覆盖
                # job_admission_max_age_seconds 的最大配置值 86400s=1 天），
                # 读取时自动续期，等待用户确认的 waiting_input 断点不会被误杀。
                # 任务进终态时 guarded_job_write 还会主动 delete_thread，TTL 只是兜底。
                saver = RedisSaver(settings.redis_url, ttl={
                    "default_ttl": 3 * 24 * 60,  # 单位是分钟：3 天
                    "refresh_on_read": True,
                })
                saver.setup()
                _checkpointer = saver
                logger.info("LangGraph Redis Checkpointer 已就绪（interrupt/恢复可用）")
        except Exception as exc:
            logger.warning(f"Checkpointer 初始化失败，interrupt 功能不可用: {exc}")
            _checkpointer = None
        # setup 完成（或确定失败）后才置标志，避免竞态期间其他线程拿到半初始化状态
        _checkpointer_initialized = True
    return _checkpointer


# ---------------------------------------------------------------------------
# 节点
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# research 并行扇出：四个独立节点（产品化计划 7.1/批1）
# 每个节点只写自己的 context key，由 state.merge_context reducer 合并；
# 单分支失败只产生自己的 warning 并降级，不影响其他分支。
# ---------------------------------------------------------------------------

_RESEARCH_DEFAULTS = {
    "attractions": "景点检索暂不可用",
    "weather": "天气查询暂不可用",
    "hotels": "酒店检索暂不可用",
}


def poi_research_node(state: PlanningState, config: RunnableConfig) -> dict:
    """无攻略时优先联网生成并核验草案；用户已有攻略候选时沿用既有研究。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    request: TripRequest = state["request"]
    planner.report_progress(
        callback, 12, "parallel_research", "景点 Agent 已开始工作", "attractions", "running"
    )
    from ..services import place_nomination_service as nomination
    if not request.candidate_places and nomination.available():
        planner.report_progress(callback, 16, "tourism_search", "正在提名候选地点并核对位置", "attractions", "running")
        # 候选池缓存（请求画像维度）：命中只省"找资料"，高德物化核对照常执行。
        # 走 cache_get_or_load：同 key 并发只跑一次联网研究，空结果记短期 negative。
        from ..services.plan_cache_service import cache_get_or_load, candidates_key
        ckey = candidates_key(request)
        holder: dict = {}

        def _load_candidates():
            rows, skeleton = research_tourism(request)
            holder["skeleton"] = skeleton
            return {"candidates": [c.model_dump(mode="json") for c in rows]}

        try:
            cached = cache_get_or_load("candidates", ckey, _load_candidates)
        except TourismResearchError as exc:
            planner.report_progress(callback, 30, "tourism_validation", str(exc), "attractions", "degraded")
            # 把可展示原因带到汇合点，统一停止；绝不走旧景点检索绕过核验。
            return {"context": {"tourism_error": str(exc), "tourism_error_details": exc.details}}
        except Exception:
            # 存储或适配器异常同样不能绕过选点核验；对外只显示固定原因。
            return {"context": {"tourism_error": "联网选点服务暂不可用，请稍后重试"}}
        if cached is None:
            return {"context": {"tourism_error": "联网选点服务暂未返回可用地点"}}
        skeleton_raw = holder.get("skeleton")
        if skeleton_raw is None:
            planner.report_progress(callback, 30, "tourism_validation",
                                    f"候选池缓存命中，复用 {len(cached['candidates'])} 个已核对地点",
                                    "attractions", "completed")
            return {"context": {"attractions": "地点已由联网资料和高德核对，按草案继续落地。",
                                "tourism_candidates": cached["candidates"]}}
        planner.report_progress(callback, 30, "tourism_validation", f"已核对 {len(cached['candidates'])} 个同城旅游地点", "attractions", "completed")
        return {"context": {"attractions": "地点已由联网资料和高德核对，按草案继续落地。",
                            "tourism_candidates": cached["candidates"],
                            "tourism_skeleton": skeleton_raw}}
    try:
        value, warning = planner.run_agent_safely(
            planner.attraction_agent,
            planner.build_attraction_query(request),
            "景点检索",
        )
    except Exception as exc:
        value = _RESEARCH_DEFAULTS["attractions"]
        warning = f"景点 Agent未完成：{planner.friendly_error(exc)}。"
    planner.report_progress(
        callback, 30, "parallel_research",
        f"景点 Agent{'已降级' if warning else '已完成'}",
        "attractions", "degraded" if warning else "completed",
    )
    return {"context": {"attractions": value}, "warnings": [warning] if warning else []}


def weather_research_node(state: PlanningState, config: RunnableConfig) -> dict:
    """天气研究分支：目的地天气预报查询（城市维度短缓存，TTL 30 分钟）。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    request: TripRequest = state["request"]
    planner.report_progress(
        callback, 12, "parallel_research", "天气 Agent 已开始工作", "weather", "running"
    )
    from ..services.plan_cache_service import cache_get_or_load
    wkey = (request.city or "").strip()
    # holder 为空说明本次没跑 loader（命中缓存或等到了并发重建的结果）。
    holder: dict = {}

    def _load_weather():
        try:
            value, warning = planner.run_agent_safely(
                planner.weather_agent,
                f"请查询{request.city}的天气信息",
                "天气查询",
            )
        except Exception as exc:
            value = _RESEARCH_DEFAULTS["weather"]
            warning = f"天气 Agent未完成：{planner.friendly_error(exc)}。"
        holder["value"], holder["warning"] = value, warning
        # 降级文案不缓存；返回 None 会落 60 秒 negative，避免反复打天气工具。
        if warning or not value or value == _RESEARCH_DEFAULTS["weather"]:
            return None
        return {"weather": value}

    cached = cache_get_or_load("weather", wkey, _load_weather)
    if cached is not None and not holder:
        planner.report_progress(callback, 45, "parallel_research", "天气摘要缓存命中", "weather", "completed")
        return {"context": {"weather": cached["weather"]}}
    if holder:
        value, warning = holder.get("value"), holder.get("warning")
    else:
        value, warning = (cached or {}).get("weather"), None
    planner.report_progress(
        callback, 45, "parallel_research",
        f"天气 Agent{'已降级' if warning else '已完成'}",
        "weather", "degraded" if warning else "completed",
    )
    return {"context": {"weather": value}, "warnings": [warning] if warning else []}


def hotel_research_node(state: PlanningState, config: RunnableConfig) -> dict:
    """酒店固定检索：不让模型反复决策、查详情或扩写推荐。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    request: TripRequest = state["request"]
    planner.report_progress(
        callback, 12, "parallel_research", "正在快速检索酒店地点", "hotels", "running"
    )
    try:
        hotels, warning = research_hotels(request)
        value = hotels_digest(hotels)
    except Exception as exc:
        value = _RESEARCH_DEFAULTS["hotels"]
        hotels = []
        warning = "酒店地点检索暂不可用，住宿暂按档次预留预算。"
    planner.report_progress(
        callback, 60, "parallel_research",
        f"酒店检索{'已降级，保留住宿预算' if warning else '已完成'}",
        "hotels", "degraded" if warning else "completed",
    )
    return {"context": {"hotels": value, "hotel_candidates": [h.model_dump(mode="json") for h in hotels]},
            "warnings": [warning] if warning else []}


def intercity_research_node(state: PlanningState, config: RunnableConfig) -> dict:
    """跨城交通研究分支：无出发地时静默跳过（与旧行为一致，不产生事件）。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    request: TripRequest = state["request"]
    if request.destination_only or not request.origin_city:
        return {}
    planner.report_progress(
        callback, 12, "parallel_research", "交通 Agent 已开始工作", "transportation", "running"
    )
    try:
        value, warning = planner.query_transportation_context(request)
        transportation = value[0]
        cost = value[1]
        # 兼容测试替身及旧的自定义交通分支返回值。
        option = value[2] if len(value) > 2 else None
    except Exception as exc:
        transportation, cost, option = "", 0, None
        warning = f"交通 Agent未完成：{planner.friendly_error(exc)}。"
    planner.report_progress(
        callback, 70, "parallel_research",
        f"交通 Agent{'已降级' if warning else '已完成'}",
        "transportation", "degraded" if warning else "completed",
    )
    return {
        "context": {
            "transportation": transportation,
            "intercity_cost_per_person": cost,
            "transportation_option": option,
        },
        "warnings": [warning] if warning else [],
    }


def _planner_query_with_candidates(
    planner: MultiAgentTripPlanner, request: TripRequest, context: dict
) -> str:
    """构造规划 prompt；请求携带攻略候选时附加候选段落（阶段 2 候选池接入）。"""
    query = planner.build_planner_query(
        request,
        context.get("attractions", "景点检索暂不可用"),
        context.get("weather", "天气查询暂不可用"),
        context.get("hotels", "酒店检索暂不可用"),
        context.get("transportation", ""),
    )
    # 必去/想去候选的硬约束与已核对坐标只通过 prompt 传递；excluded 已在上游过滤
    memory = getattr(request, 'memory_context', '')
    return query + render_candidates_for_prompt(getattr(request, "candidate_places", []) or []) + (
        '\n长期偏好参考（仅软偏好，本轮需求与系统硬约束优先）：\n' + memory if memory else '')


# ---------------------------------------------------------------------------
# 生成段（P4 批2）：骨架 → 物化 →(回退)→ 校验/修复循环 → 候选回填
# 原 generate_plan_node 的内部管线拆成图节点：每段有独立的失败边界与
# checkpoint 断点（崩溃重试不重付已完成段的 LLM 调用）。
# ---------------------------------------------------------------------------

def skeleton_plan_node(state: PlanningState, config: RunnableConfig) -> dict:
    """骨架段（原 385-446）：汇合核验、每日容量、骨架生成（联网草案直接产出计划）。

    本段没有 DayPipelineError 就地回退——parse/materialize 移到物化段；
    模型/网络异常照旧上抛由顶层兜底。researched 模式失败即
    TourismResearchError（fail-closed：绝不切未经核验的整份重生成）。
    """
    planner = _get_planner()
    callback = _callback_from_config(config)
    request = _as_request(state["request"])
    context = state.get("context", {})
    request = bind_researched_request(request, context)
    researched = "tourism_candidates" in context

    planner.report_progress(callback, 72, "research_joined", "并行资料已汇合，准备生成行程")
    if getattr(request, "candidate_places", None) and not researched:
        planner.report_progress(
            callback, 74, "candidate_alignment", f"将优先安排你确认的 {len(request.candidate_places)} 个攻略候选地点"
        )
    if researched:
        from ..services.planner_arrangement_service import arrange_researched_plan
        try:
            trip_plan, skeleton_raw = arrange_researched_plan(request, context, planner.planner_agent.llm)
        except Exception as exc:
            from ..services.planning_repair_service import record_planning_diagnostic
            details = {"error_type": type(exc).__name__}
            if hasattr(exc, "errors"):
                details["validation_errors"] = exc.errors(include_input=False)
            elif isinstance(exc, (ValueError, KeyError)):
                details["reason"] = str(exc)[:800]
            record_planning_diagnostic("initial_planner_rejected", **details)
            # 失败原因拼进消息：诊断 sink 只在测试与特定流程挂载，
            # 线上这条路径原来只剩"结构校验失败"，无法判断是哪条约束拦下的。
            reason = details.get("reason") or str(details.get("validation_errors") or "")[:300]
            raise TourismResearchError(
                "Planner 编排结构校验失败，未切换为未经核验的整份重生成"
                + (f"：{reason}" if reason else ""), details) from None
        return {
            "request": request,
            "plan": trip_plan,
            "planner_response": skeleton_raw,
            "skeleton_error": None,
            "skeleton_data": {},
        }
    from ..config import get_settings
    planner.report_progress(callback, 75, "capacity", "正在计算每日时间容量")
    skeleton_prompt = _context.build_skeleton(
        request,
        build_day_capacities(request, context.get("transportation_option")),
        context.get("attractions", ""),
        context.get("hotels", ""),
    )
    planner.report_progress(callback, 78, "skeleton_generation", "正在根据时间和偏好编排行程骨架")
    if get_settings().skeleton_direct_enabled and hasattr(planner.planner_agent, 'llm'):
        # 生成行程骨架不需要工具，也不需要完整规划智能体的系统提示词。
        # 通过单次请求参数设置输出上限，避免并发修改共享客户端。
        # 推理模型会与隐藏思考共用额度，因此保留配置中的最低输出预算。
        from ..services.planner_arrangement_service import skeleton_invoke_options
        skeleton_options = dict(
            max_tokens=max(planner.planner_agent.llm.max_tokens,
                           min(16384, max(2048, request.travel_days * 450 + 512))),
            **skeleton_invoke_options(planner.planner_agent.llm),
        )
        skeleton_raw = planner.planner_agent.llm.invoke([
            {'role': 'system', 'content': '只返回紧凑的行程骨架JSON，不输出推理过程、不调用工具。'},
            {'role': 'user', 'content': skeleton_prompt},
        ], **skeleton_options)
    else:
        skeleton_raw = planner.run_agent_fresh(planner.planner_agent, skeleton_prompt)
    # 若后续结构校验仍需修复，至少把原始骨架交给修复器，不能传空字符串。
    return {
        "request": request,
        "planner_response": skeleton_raw,
        "skeleton_error": None,
        "skeleton_data": {"raw": skeleton_raw},
    }


def materialize_plan_node(state: PlanningState, config: RunnableConfig) -> dict:
    """物化段（原 447-450）：骨架名称 → 地图核对过的实体。

    DayPipelineError（parse/materialize）不再就地回退，写 skeleton_error 旗标
    由条件边路由到 fallback_plan；researched 模式直通（计划已在骨架段产出）。
    容量是确定性纯函数，这里现场重建，与单次执行行为等价。
    """
    planner = _get_planner()
    callback = _callback_from_config(config)
    request = _as_request(state["request"])
    context = state.get("context", {})
    if "tourism_candidates" in context:
        return {}
    raw = (state.get("skeleton_data") or {}).get("raw") or state.get("planner_response", "")
    try:
        capacities = build_day_capacities(request, context.get("transportation_option"))
        skeletons, overall = parse_skeleton(raw, capacities)
        planner.report_progress(callback, 82, "materializing", "正在用地图数据填充景点坐标")
        trip_plan = materialize_skeleton(request, skeletons, overall)
    except DayPipelineError as exc:
        logger.warning(f"日编排管线回退单次生成：{exc}")
        planner.report_progress(callback, 78, "fallback_generation", "骨架需要调整，正在重新生成完整行程")
        return {"skeleton_error": str(exc)}
    return {"plan": trip_plan, "skeleton_error": None}


def fallback_plan_node(state: PlanningState, config: RunnableConfig) -> dict:
    """回退段（原 459-464）：旧模式骨架管线失败时的完整 JSON 生成。

    只有旧模式能到这里；researched 模式失败在骨架段就已明确停止。
    """
    planner = _get_planner()
    request = _as_request(state["request"])
    context = state.get("context", {})
    planner_query = _planner_query_with_candidates(planner, request, context)
    planner_response = planner.run_agent_fresh(planner.planner_agent, planner_query)
    logger.debug(f"行程规划结果: {planner_response[:300]}...")
    trip_plan = planner.parse_response(planner_response, request)
    return {"plan": trip_plan, "planner_response": planner_response}


def repair_plan_node(state: PlanningState, config: RunnableConfig) -> dict:
    """循环①修复轮（原 467-479）：受限重规划 + 择优采用，回跳 plan_check 复核。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    request = _as_request(state["request"])
    trip_plan = _as_plan(state["plan"])
    planner_response = state.get("planner_response", "")
    logger.warning("Validator发现结构性问题，执行一次受限重规划...")
    planner.report_progress(callback, 89, "repair_generation", "发现结构问题，正在自动修复")
    repaired_plan = planner.repair_plan(request, planner_response)
    if (
        not planner.needs_repair(repaired_plan, request)
        and planner.plan_score(repaired_plan, request) > planner.plan_score(trip_plan, request)
    ):
        trip_plan = repaired_plan
        trip_plan.planning_iterations = 2
        trip_plan.warnings.append("初始计划未通过结构校验，系统已自动修复一次。")
    else:
        trip_plan.warnings.append("自动修复未产生更好的结果，已保留原计划。")
    return {"plan": trip_plan, "replan_count": 1, "plan_needs_repair": False}


def plan_check_node(state: PlanningState, config: RunnableConfig) -> dict:
    """校验段（原 451、465-466 判定 + 481-497 收尾）：结构判定与候选回填。

    循环①：判定失败且 RecoveryPolicy 给出预算内 REPAIR 时置旗标交条件边路由
    repair_plan；第二轮进入（已修或预算用尽）则执行收尾并清旗标——循环必然终止。
    结构判定实现已上收 harness（ActVerifier.needs_repair），planner.needs_repair
    保留兼容入口（测试替身覆盖于此，与生产语义一致）。
    """
    planner = _get_planner()
    callback = _callback_from_config(config)
    request = _as_request(state["request"])
    context = state.get("context", {})
    trip_plan = _as_plan(state["plan"])
    researched = "tourism_candidates" in context
    planner.report_progress(callback, 86, "validating", "正在校验计划结构与可执行性")
    replan_count = state.get("replan_count", 0)
    if not researched and planner.needs_repair(trip_plan, request):
        if RecoveryPolicy().decide_repair("plan_structure", replan_count, max_rounds=1) is RecoveryAction.REPAIR:
            return {"plan_needs_repair": True}
    # ---- 收尾（循环终态，只执行一次）----
    # 候选对账：回填已核对坐标/poi_id，必去缺失写提示（不强制塞入行程）
    trip_plan.warnings.extend(apply_candidates_to_plan(trip_plan, request))
    if "hotel_candidates" in context:
        # 联网草案不含酒店名时，也使用同一批真实候选回填坐标与地址。
        bind_hotels_to_plan(trip_plan, request, context["hotel_candidates"])
    if researched:
        enforce_researched_plan(trip_plan, context["tourism_candidates"],
                                allow_empty_dates={d.date for d in trip_plan.days if not d.attractions})
        trip_plan.warnings.append("景点由模型提名并经高德核对位置；推荐理由是 AI 参考，不等于营业时间、预约或门票已核实。")
    trip_plan.warnings.extend(state.get("warnings", []))
    return {
        "plan": trip_plan,
        "plan_needs_repair": False,
        "replan_count": replan_count,
        "intercity_cost_per_person": context.get("intercity_cost_per_person", 0),
        "transportation_option": context.get("transportation_option"),
    }


def downgrade_accommodation(request: TripRequest) -> Optional[TripRequest]:
    """住宿降级一档；已是最低档返回 None。"""
    try:
        idx = _ACCOMMODATION_TIERS.index(request.accommodation)
    except ValueError:
        return None
    if idx == 0:
        return None
    data = request.model_dump()
    data["accommodation"] = _ACCOMMODATION_TIERS[idx - 1]
    return TripRequest.model_validate(data)


# ---------------------------------------------------------------------------
# 多路线选择 interrupt（骨架先行，产品化计划四-3）：
# 方案由确定性代码从当前偏好构造（住宿档位/节奏变体），不额外消耗 LLM token；
# 用户选中方向后再完整生成。未来可换成 LLM 产出差异化骨架。
# ---------------------------------------------------------------------------

def _accommodation_shift(request: TripRequest, offset: int) -> Optional[str]:
    """住宿档位平移：offset=+1 升档 / -1 降档；越界或未知档次返回 None。"""
    try:
        idx = _ACCOMMODATION_TIERS.index(request.accommodation)
    except ValueError:
        return None
    target = idx + offset
    if not 0 <= target < len(_ACCOMMODATION_TIERS):
        return None
    return _ACCOMMODATION_TIERS[target]


def _build_route_options(request: TripRequest) -> list[dict]:
    """构造 2-3 个行程方向选项：当前偏好 / 舒适升级 / 经济轻松。"""
    options = [{
        "value": "balanced",
        "label": f"按当前偏好生成（{request.accommodation} · {request.pace}节奏）",
        "description": "严格按你填写的住宿档次与行程节奏",
    }]
    upgrade = _accommodation_shift(request, +1)
    if upgrade:
        options.append({
            "value": "comfort",
            "label": f"舒适升级（住宿升为{upgrade}）",
            "description": "住宿更好，预算会相应提高",
        })
    downgrade = _accommodation_shift(request, -1)
    if downgrade:
        options.append({
            "value": "economy",
            "label": f"经济轻松（住宿降为{downgrade} · 轻松节奏）",
            "description": "更省钱，景点安排更宽松",
        })
    return options


def _apply_route_choice(request: TripRequest, answer: str) -> TripRequest:
    """把用户选择的方向落成请求参数调整；未知选择按当前偏好。"""
    if answer == "comfort":
        upgrade = _accommodation_shift(request, +1)
        if upgrade:
            return request.model_copy(update={"accommodation": upgrade})
    if answer == "economy":
        downgrade = _accommodation_shift(request, -1)
        if downgrade:
            return request.model_copy(
                update={"accommodation": downgrade, "pace": "relaxed"}
            )
    return request


def route_confirm_node(state: PlanningState, config: RunnableConfig) -> dict:
    """多路线选择 interrupt：生成前让用户选行程方向。

    仅在请求显式开启（ask_route_options）且有可选差异时暂停；
    resume 后按选择调整住宿/节奏，再进入生成段（skeleton_plan 起的管线）。
    """
    planner = _get_planner()
    callback = _callback_from_config(config)
    request = _as_request(state["request"])
    if not getattr(request, "ask_route_options", False):
        return {}

    options = _build_route_options(request)
    if len(options) <= 1:
        return {}  # 档位已到边界，没有有意义的变体
    planner.report_progress(callback, 70, "route_confirm", "已准备多个行程方向，等待选择")
    answer = interrupt({
        "type": "route_confirm",
        # 每次提问生成新编号：用户手里的旧卡片再点回来时，服务端能认出它已过期。
        # RedisSaver 恢复时读不到 task.interrupts，靠任务记录里的这份编号兜住。
        "question_id": uuid4().hex,
        "question": "生成前先选一个行程方向（都会包含你确认的攻略候选地点）：",
        "options": options,
        "progress": 70,
        "current_accommodation": request.accommodation,
        "current_pace": request.pace,
    })
    adjusted = _apply_route_choice(request, str(answer))
    planner.report_progress(
        callback, 72, "route_confirmed", f"已按「{adjusted.accommodation} · {adjusted.pace}节奏」方向生成行程"
    )
    return {"request": adjusted}


def budget_confirm_node(state: PlanningState, config: RunnableConfig) -> dict:
    """预算确认 interrupt：超预算时暂停询问用户是否降级住宿重新生成。

    - 生成路径的 `parse_response` 会 pop budget（预算延迟到 finalize 算），
      所以这里必须**现算**预算判断，读 plan.budget 恒为 None（曾因此死代码）；
    - 恢复执行时 interrupt() 返回用户答案（"downgrade" / "keep"）；
    - 最多降级重生成 1 次（budget_downgrade_attempts 熔断），防循环。
    """
    planner = _get_planner()
    callback = _callback_from_config(config)
    request = _as_request(state["request"])
    plan = _as_plan(state.get("plan"))
    attempts = state.get("budget_downgrade_attempts", 0)
    intercity_cost = state.get("intercity_cost_per_person", 0)
    # 现算预算：plan.budget 在生成路径上尚未填充（fallback 模板除外）
    budget = (
        plan.budget
        if plan and plan.budget is not None
        else (
            ActVerifier(trip_quality_service).calculate_budget(plan, request, intercity_cost_per_person=intercity_cost)
            if plan
            else None
        )
    )

    if (
        plan is None
        or not request.budget_limit
        or budget is None
        or not budget.over_budget
        or attempts >= 1
    ):
        return {}

    # 只有估算下限就已超支才值得打断用户；区间内浮动的情况由收尾写成提示，
    # 否则用户会被一个本身有误差的数字反复要求改需求。
    over_amount = budget.estimate_low - request.budget_limit
    answer = interrupt({
        "type": "budget_confirm",
        "question_id": uuid4().hex,
        "question": (
            f"当前预算估算 ¥{budget.estimate_low}~¥{budget.estimate_high}"
            f"（点估计 ¥{budget.total}），即使按下限也已超出上限 ¥{request.budget_limit}（超 ¥{over_amount}）。"
            f"是否将住宿从「{request.accommodation}」降级一档后重新生成？"
        ),
        "over_budget_amount": over_amount,
        "budget_limit": request.budget_limit,
        "budget_low": budget.estimate_low,
        "budget_high": budget.estimate_high,
        "current_accommodation": request.accommodation,
        "options": [
            {"value": "downgrade", "label": "降级住宿重新生成"},
            {"value": "keep", "label": "保留当前计划"},
        ],
    })

    if answer not in ("downgrade", "yes", "accept", True):
        plan.warnings.append("用户确认保留超出预算的计划。")
        # 必须把 plan 写回 state：Redis 模式下 _as_plan 是重建的新对象，
        # 只改本地副本不返回的话警告会随节点结束而丢失
        return {"plan": plan}

    downgraded = downgrade_accommodation(request)
    if downgraded is None:
        plan.warnings.append("已是最低住宿档次，无法降级，保留当前计划。")
        return {}

    planner.report_progress(
        callback, 90, "replanning", f"住宿已降级为「{downgraded.accommodation}」，正在重新生成行程"
    )
    context = state.get("context", {})
    # 降级重排同样携带攻略候选，用户必去地点不因预算降级丢失
    planner_query = _planner_query_with_candidates(planner, downgraded, context)
    planner_response = planner.run_agent_fresh(planner.planner_agent, planner_query)
    new_plan = planner.parse_response(planner_response, downgraded)
    if planner.needs_repair(new_plan, downgraded):
        new_plan = planner.repair_plan(downgraded, planner_response)
    new_plan.warnings.append(
        f"为满足预算上限 ¥{request.budget_limit}，住宿已降级为「{downgraded.accommodation}」并重新生成。"
    )
    new_plan.warnings.extend(apply_candidates_to_plan(new_plan, downgraded))
    new_plan.warnings.extend(state.get("warnings", []))
    return {
        "plan": new_plan,
        "request": downgraded,
        "planner_response": planner_response,
        "budget_downgrade_attempts": attempts + 1,
        "intercity_cost_per_person": context.get("intercity_cost_per_person", 0),
        "transportation_option": _as_transportation_option(context.get("transportation_option")),
    }


def _as_transportation_option(value: Any):
    """transportation_option 的 lc 包装还原守卫（RedisSaver resume 后是包装 dict，
    finalize 里 .departure_time 等属性访问会 AttributeError 导致整单降级模板）。"""
    from ..models.schemas import TransportationOption

    value = _unwrap_lc_deep(value)
    if isinstance(value, dict):
        return TransportationOption.model_validate(value)
    return value


# ---------------------------------------------------------------------------
# 交付段（P4 批2）：路线收尾 →(交付校验 ↔ 局部修复) 循环②→ 交付
# 原 finalize_plan_node 拆为四节点；联网核验保持"生成后一次 + 交付前一次"
# 的成对语义（validate_plan 首轮核验 / deliver_plan 末次门禁）。
# ---------------------------------------------------------------------------

def schedule_finalize_node(state: PlanningState, config: RunnableConfig) -> dict:
    """路线收尾（原 707-725）：质量服务重建时间轴、预算复核与路线优化。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    trip_plan = _as_plan(state["plan"])
    request = _as_request(state["request"])
    context = state.get("context", {})
    planner.report_progress(callback, 93, "optimizing", "正在核对游玩顺序与参考耗时、路线和预算")
    trip_plan = ActVerifier(trip_quality_service).finalize_plan(
        trip_plan,
        request,
        intercity_cost_per_person=state.get("intercity_cost_per_person", 0),
        transportation_option=_as_transportation_option(state.get("transportation_option")),
        resolve_routes=True,
        bind_meals=False,
        preserve_arrangement="tourism_candidates" in context,
    )
    return {"plan": trip_plan}


def validate_plan_node(state: PlanningState, config: RunnableConfig) -> dict:
    """交付校验段（原 726-736）：联网核验、一次性补位、反馈判定。

    修复与否由 RecoveryPolicy.decide_repair("plan_delivery") 决定，节点只落旗标；
    enforce 与补位仅首轮执行（末次门禁在 deliver_plan，成对语义与现网一致）。
    """
    planner = _get_planner()
    callback = _callback_from_config(config)
    context = dict(state.get("context", {}))
    trip_plan = _as_plan(state["plan"])
    request = _as_request(state["request"])
    issues: list[str] = []
    updates: dict[str, Any] = {}
    if "tourism_candidates" in context:
        # enforce 成对语义：本节点首轮一次 + deliver_plan 末次门禁一次。
        # 修复回跳的第二轮不再重复核验（末次门禁覆盖修复结果）。
        if state.get("repair_rounds", 0) == 0:
            enforce_researched_plan(trip_plan, context["tourism_candidates"],
                                    allow_empty_dates={d.date for d in trip_plan.days if not d.attractions})
            from ..services.planning_supplement_service import supplement_candidates_once
            request = supplement_candidates_once(trip_plan, request)
            # 扩充的是系统候选池，最终校验必须使用同一池，不能把合法新增误判为越界。
            context = dict(context, tourism_candidates=[c.model_dump(mode="json") for c in request.candidate_places])
            updates.update({"request": request, "context": context})
        updates["plan"] = trip_plan
        from ..services.planning_feedback_service import build_planning_feedback
        review = build_planning_feedback(trip_plan, request)
        if review.conflicts or any(w.type == "underfilled_day" for w in review.soft_warnings):
            issues.append("conflicts_or_underfilled")
    # 只有决策为 REPAIR 才落路由旗标；预算用尽时清空 issues——
    # route_after_validate 只看旗标，若超限仍写 issues 会造成 repair_round 死循环。
    if issues and RecoveryPolicy().decide_repair(
            "plan_delivery", state.get("repair_rounds", 0),
            max_rounds=state.get("max_repairs", 1)) is RecoveryAction.REPAIR:
        planner.report_progress(callback, 94, "local_repair", "正在检查排程冲突与偏空日期的备用候选")
        updates["plan_issues"] = issues
        return updates
    updates["plan_issues"] = []
    return updates


def repair_round_node(state: PlanningState, config: RunnableConfig) -> dict:
    """循环②局部修复轮（原 738-743）：只动 editable 天、补备用候选，每轮到顶一次模型调用。"""
    trip_plan = _as_plan(state["plan"])
    request = _as_request(state["request"])
    from ..services.planning_repair_service import repair_planning_once
    trip_plan, _, repaired = repair_planning_once(
        trip_plan, request, _get_repair_llm(),
        intercity_cost=state.get("intercity_cost_per_person", 0),
    )
    if repaired:
        trip_plan.planning_iterations = 2
    return {"plan": trip_plan, "repair_rounds": state.get("repair_rounds", 0) + 1}


def deliver_plan_node(state: PlanningState, config: RunnableConfig) -> dict:
    """交付段（原 744-771）：末次联网门禁、空天说明、贴士与反馈合并，产出 result 契约键。"""
    planner = _get_planner()
    callback = _callback_from_config(config)
    trip_plan = _as_plan(state["plan"])
    request = _as_request(state["request"])
    context = dict(state.get("context", {}))
    if "tourism_candidates" in context:
        still_empty = [d for d in trip_plan.days if not d.attractions]
        if still_empty:
            # 补位与补搜都试过了：交付出带空天的行程并说清楚，不再整单失败。
            trip_plan.warnings.append(
                "第 " + "、".join(str(d.day_index + 1) for d in still_empty)
                + " 天未能补到可核验地点，已留空；可换个说法或导入一篇攻略再试。")
        enforce_researched_plan(trip_plan, context["tourism_candidates"],
                                allow_empty_dates={d.date for d in trip_plan.days if not d.attractions})
    # 总体建议：基于完整行程（含预算/天气/交通约束）重写为多条实用贴士；
    # 失败保留骨架阶段的两三句话原文，绝不影响主流程出结果
    planner.report_progress(callback, 96, "tips", "正在根据完整行程整理出行建议")
    try:
        trip_plan.overall_suggestions = trip_quality_service.refine_overall_suggestions(
            trip_plan, request
        )
    except Exception:
        pass
    # 校验统一门面接活：交付前结构核对进诊断事件（不参与路由，避免双重判定漂移）
    try:
        structural = ActVerifier(trip_quality_service).validate_plan(trip_plan, request)
    except Exception:
        structural = []
    from ..infrastructure.task_trace import emit
    emit("harness", "validate_plan", "completed",
         reason=f"structural_issues={len(structural or [])}")
    if trip_plan.is_fallback:
        planner.report_progress(
            callback, 97, "degraded", "生成结果不完整，已切换为参考计划并标注原因"
        )
    else:
        planner.report_progress(callback, 97, "finalized", "行程与出行建议已整理完成")

    from ..services.planning_feedback_service import build_planning_feedback
    feedback = build_planning_feedback(trip_plan, request)
    trip_plan.warnings = list(dict.fromkeys([*trip_plan.warnings, *[w.message for w in feedback.soft_warnings]]))
    return {"result": trip_plan, "planning_feedback": feedback.model_dump(mode="json"), "context": context}


# ---------------------------------------------------------------------------
# 图构建
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 条件边路由（P4 批2）：判定由节点落旗标，路由只读旗标——
# 策略语义（修不修、何时停）在 harness.RecoveryPolicy，图只翻译为边。
# ---------------------------------------------------------------------------

def route_after_materialize(state: PlanningState) -> str:
    """骨架管线失败 → fallback_plan；否则进入校验。"""
    return "fallback_plan" if state.get("skeleton_error") else "plan_check"


def route_after_plan_check(state: PlanningState) -> str:
    """循环①：结构判定失败且预算内（plan_check 已问过 RecoveryPolicy）→ repair_plan。"""
    return "repair_plan" if state.get("plan_needs_repair") else "ready"


def route_after_validate(state: PlanningState) -> str:
    """循环②：交付校验有硬冲突/密度不足且轮次可用（validate 已问过 RecoveryPolicy）→ repair_round。"""
    return "repair_round" if "conflicts_or_underfilled" in (state.get("plan_issues") or []) else "ready"


def build_planning_graph(checkpointer: Any = None):
    """编译规划图（P4 批2：生成/交付双段拆解，受限修复显式为条件边循环）。

    带 checkpointer 时插入 route_confirm / budget_confirm 两个 interrupt 节点
    （interrupt 依赖 checkpointer 持久化断点）；无 checkpointer 不插确认节点，
    其余拓扑同构。循环① plan_check↔repair_plan（≤1 轮）、
    循环② validate_plan↔repair_round（≤max_repairs 轮，默认 1，与现网等价），
    轮次上限由 harness.RecoveryPolicy 判定，回边必然使旗标终态收敛。
    """
    builder = StateGraph(PlanningState)
    builder.add_node("poi_research", poi_research_node)
    builder.add_node("weather_research", weather_research_node)
    builder.add_node("hotel_research", hotel_research_node)
    builder.add_node("intercity_research", intercity_research_node)
    builder.add_node("skeleton_plan", skeleton_plan_node)
    builder.add_node("materialize_plan", materialize_plan_node)
    builder.add_node("fallback_plan", fallback_plan_node)
    builder.add_node("plan_check", plan_check_node)
    builder.add_node("repair_plan", repair_plan_node)
    builder.add_node("schedule_finalize", schedule_finalize_node)
    builder.add_node("validate_plan", validate_plan_node)
    builder.add_node("repair_round", repair_round_node)
    builder.add_node("deliver_plan", deliver_plan_node)

    # research 并行扇出：四个节点同一超步并发执行，reducer 合并各自 context key
    research_nodes = ("poi_research", "weather_research", "hotel_research", "intercity_research")
    if checkpointer is not None:
        # 带 Checkpointer：先多路线选择 interrupt，再生成，再预算确认 interrupt
        builder.add_node("route_confirm", route_confirm_node)
        builder.add_node("budget_confirm", budget_confirm_node)
        for node in research_nodes:
            builder.add_edge(START, node)
            builder.add_edge(node, "route_confirm")
        builder.add_edge("route_confirm", "skeleton_plan")
        ready_target = "budget_confirm"
        builder.add_edge("budget_confirm", "schedule_finalize")
    else:
        # 无 Checkpointer（内存模式）：interrupt 不可用，校验后直接收尾
        for node in research_nodes:
            builder.add_edge(START, node)
            builder.add_edge(node, "skeleton_plan")
        ready_target = "schedule_finalize"
    builder.add_edge("skeleton_plan", "materialize_plan")
    builder.add_conditional_edges("materialize_plan", route_after_materialize,
                                  {"fallback_plan": "fallback_plan", "plan_check": "plan_check"})
    builder.add_edge("fallback_plan", "plan_check")
    builder.add_conditional_edges("plan_check", route_after_plan_check,
                                  {"repair_plan": "repair_plan", "ready": ready_target})
    builder.add_edge("repair_plan", "plan_check")
    builder.add_edge("schedule_finalize", "validate_plan")
    builder.add_conditional_edges("validate_plan", route_after_validate,
                                  {"repair_round": "repair_round", "ready": "deliver_plan"})
    builder.add_edge("repair_round", "validate_plan")
    builder.add_edge("deliver_plan", END)
    return builder.compile(checkpointer=checkpointer) if checkpointer else builder.compile()


def get_planning_graph():
    """图只编译一次，复用于所有任务；是否带 checkpointer 取决于 Redis 可用性。"""
    global _planning_graph
    if _planning_graph is None:
        _planning_graph = build_planning_graph(get_checkpointer())
    return _planning_graph


def reset_compiled_graph() -> None:
    """重置编译缓存（测试与 Checkpointer 可用性变化时使用）。"""
    global _planning_graph
    _planning_graph = None


# ---------------------------------------------------------------------------
# 同步执行入口（当前 Worker 为线程模型；P3 换 Async Worker 时改为 await）
# ---------------------------------------------------------------------------

def run_planning_graph(
    request: TripRequest,
    progress_callback: ProgressCallback = None,
    job_id: str = "",
    resume_value: Any = None,
    recover: bool = False,
    expected_question: Any = None,
) -> TripPlan:
    """同步执行规划图；旧模式异常可返回参考计划，联网核验失败明确停止。

    resume_value 不为 None 时，恢复 job_id 对应断点继续执行（interrupt 之后）。
    图触发 interrupt 时抛出 PlanningWaitingInput（由 Worker 落 waiting_input 状态）。
    """
    if progress_callback:
        progress_callback(3, "initializing", "正在准备地图工具与规划服务")
    planner = _get_planner()
    # 债 10：把本次规划链路实际用到的提示词版本记进诊断事件。
    # 以前出问题回答不了"这次结果用的哪版提示词"；现在拿 job 诊断里的
    # prompt_version 字段到 prompt_templates.PROMPT_VERSIONS 对账即可。
    from ..infrastructure.task_trace import emit
    from ..services.prompt_templates import prompt_versions
    emit('prompt', 'planning_chain', 'used', prompt_version=prompt_versions(
        'planner_static_system', 'attraction_agent', 'weather_agent',
        'hotel_agent', 'transport_agent', 'day_skeleton'))
    planner.report_progress(progress_callback, 5, "initializing", "正在理解旅行需求与约束")
    degraded_warnings: list[str] = []
    try:
        config = {
            "configurable": {
                "progress_callback": progress_callback,
                "thread_id": job_id or "adhoc",
            }
        }
        graph=get_planning_graph()
        should_inspect = bool((recover or resume_value is not None) and job_id and graph.checkpointer)
        checkpoint = graph.get_state(config) if should_inspect else None
        compatible, compat_reason = _is_checkpoint_compatible(checkpoint)
        if not compatible:
            emit("runtime", "checkpoint", "incompatible", reason=compat_reason)
            if resume_value is not None:
                raise CheckpointIncompatibleError("规划流程已更新，旧确认卡片已失效，请重新生成行程")
            # 自动恢复场景：安全丢弃不兼容旧断点，回退为新状态重跑，不带病继续。
            try:
                graph.checkpointer.delete_thread(job_id)
            except Exception:
                pass
            checkpoint = None
        if checkpoint and checkpoint.values and not checkpoint.next and checkpoint.values.get('result'):
            return _as_plan(checkpoint.values['result'])
        interrupted=bool(checkpoint and any(getattr(task,'interrupts',()) for task in checkpoint.tasks))
        if interrupted and resume_value is not None and expected_question:
            questions=[getattr(interrupt,'value',None) for task in checkpoint.tasks for interrupt in getattr(task,'interrupts',())]
            if expected_question not in questions:
                resume_value=None  # 旧选项已处理，当前流程已经进入另一轮确认。
        # 用户回答必须优先于"继续待执行节点"。RedisSaver 0.2.1 恢复出的
        # task.interrupts 可能是空的（内存 saver 则正常），此时 interrupted 为 False，
        # 若先判 pending 节点就会用 payload=None 重新执行确认节点，导致
        # "回答了却再次暂停"的死循环。生产 resume 消息不带 recover，走不到这里；
        # 但 resume 后失败再重试（重试负载带 recover）会命中，必须按回答优先。
        if resume_value is not None and job_id:
            payload: Any = Command(resume=resume_value)
        elif checkpoint and checkpoint.next and not interrupted:
            emit('runtime','checkpoint','resumed',reason='pending_nodes')
            payload=None
        elif checkpoint and (checkpoint.next or interrupted):
            # 有可续的断点：可能是待执行节点，也可能只剩"等人回答"的那个节点。
            # 后者在普通失败重试时（不是用户回答）会重新进入该节点并再次暂停、重建卡片，
            # 比从头跑一遍所有研究节点便宜得多。
            emit('runtime','checkpoint','resumed',reason='pending_nodes' if checkpoint.next else 'rebuilt_interrupt')
            payload=None
        else:
            payload = PlanningState(
                # 债 4：原来的 mode="plan" 已删——它只写不读，"哪张图"由入口函数
                # 本身决定，不需要 state 里再背一个标签字段。
                schema_version=PLANNING_STATE_SCHEMA_VERSION,
                job_id=job_id,
                request=request,
                warnings=[],
                # P4 批2：交付段循环②的修复轮上限（与现网"至多修一次"等价）
                max_repairs=1,
            )
        # 同步 invoke（勿改回 ainvoke）：langgraph-checkpoint-redis 0.2.1 的
        # RedisSaver 只实现了同步方法，aget_tuple 走基类默认直接抛
        # NotImplementedError（Windows 复现过：Redis 模式下所有规划任务失败）。
        # 本图节点全部为同步函数，sync invoke + sync checkpointer 是该版本唯一可用组合。
        final_state = graph.invoke(payload, config=config)
        interrupts = final_state.get("__interrupt__") if isinstance(final_state, dict) else None
        if interrupts:
            first = interrupts[0]
            question = getattr(first, "value", first)
            raise PlanningWaitingInput(question)
        result = final_state.get("result")
        if isinstance(result, TripPlan):
            return result
        raise RuntimeError("规划图未产出结果")
    except PlanningWaitingInput:
        raise
    except CheckpointIncompatibleError:
        raise
    except TourismResearchError as exc:
        # 核验失败属于明确业务失败，不能变成带虚构景点的“成功参考计划”。
        planner.report_progress(progress_callback, 97, "tourism_rejected", str(exc))
        raise
    except Exception as exc:
        from ..services import place_nomination_service as nomination
        if not request.candidate_places and nomination.available():
            # 收尾等其他节点异常也不能把已启用的核验模式降级成未验证参考计划。
            raise TourismResearchError("联网行程未能完成校验，请稍后重试或提供明确攻略") from None
        logger.error(f"生成旅行计划失败: {str(exc)}")
        import traceback
        traceback.print_exc()
        fallback = planner.create_fallback_plan(
            request,
            reason=f"规划执行失败：{planner.friendly_error(exc)}",
        )
        fallback.warnings.extend(degraded_warnings)
        planner.report_progress(
            progress_callback, 97, "degraded", "规划执行失败，已生成可用的参考计划"
        )
        return ActVerifier(trip_quality_service).finalize_plan(fallback, request)
