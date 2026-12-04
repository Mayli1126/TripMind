"""Planner 统一编排：只接受候选ID、日期、顺序和时长，不生成地图事实。"""
import json
import re
import os
from time import perf_counter
from urllib.parse import urlsplit
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .day_pipeline_service import candidate_to_attraction, build_day_capacities, _hotel_for
from ..models.schemas import TripPlan, DayPlan
from ..harness.context import (ARRANGEMENT_INSTRUCTION, PARENT_VISIT_POLICY,
                               build_planner_messages,
                               build_repair_instruction)
from .planner_examples import INITIAL_EXAMPLE


class PlaceSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: str
    duration_minutes: int = Field(ge=15, le=720)
    visit_mode: Literal["classic", "deep"] = "classic"
    duration_reason: str = Field(default="", max_length=300)
    suitable_time: Literal["day", "evening", "night", "any", "unknown"] = "unknown"
    entry_name: str = Field(default="", max_length=60)
    exit_name: str = Field(default="", max_length=60)
    recommended_child_ids: list[str] = Field(default_factory=list, max_length=12)
    internal_visit_suggestions: str = Field(default="", max_length=600)




# 首次编排只做分天、排序和估时；交通、图片与资料展示由后续步骤负责。
# 附一个虚构短例演示输出，不把完整城市攻略作为额外决策资料。


def apply_internal_visit(attraction, slot, candidates, standalone_ids):
    """把模型选择的内部玩法写进现有介绍，页面与历史保存无需另一套展示协议。"""
    ids = slot.recommended_child_ids
    if len(ids) != len(set(ids)) or any(key not in candidates or key in standalone_ids for key in ids):
        raise ValueError("内部推荐存在无效候选或与独立行程重复")
    names = [candidates[key].canonical_name for key in ids]
    details = []
    if names:
        details.append("推荐内部游玩：" + "、".join(names))
    if slot.internal_visit_suggestions:
        details.append("AI游玩建议：" + slot.internal_visit_suggestions)
    if details:
        # 用独立段落更新，修复时替换旧建议，避免连续修改后介绍反复追加。
        attraction.description = attraction.description.split("\n\n【内部游玩推荐】", 1)[0]
        attraction.description += "\n\n【内部游玩推荐】" + "；".join(details) + "。已包含在该景区建议游玩时长内。"


class ArrangementDay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: str
    theme: str
    arrangement_reason: str = Field(default="", max_length=500)
    single_place_reason: str = Field(default="", max_length=300)
    places: list[PlaceSlot] = Field(min_length=1, max_length=8)


class Arrangement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: list[ArrangementDay]
    overall_suggestions: str = ""


def planner_call_options(llm, task="arrangement"):
    """各任务独立配置输出和等待预算，不改变模型或推理强度。"""
    prefixes = {"arrangement": "LLM_PLANNER",
                "schema_repair": "LLM_SCHEMA_REPAIR", "local_repair": "LLM_LOCAL_REPAIR"}
    if task not in prefixes:
        raise ValueError("未知结构化规划任务")
    prefix = prefixes[task]
    # 默认沿用现有预算；可单独调整某一步，不再牵动其他任务。
    tokens = int(os.getenv(prefix + "_MAX_TOKENS", str(llm.max_tokens)))
    default_timeout = getattr(llm, "timeout", 180)
    if not isinstance(default_timeout, (int, float)):
        default_timeout = 180
    timeout = float(os.getenv(prefix + "_TIMEOUT", str(default_timeout)))
    if tokens <= 0 or timeout <= 0:
        raise ValueError("任务Token预算和超时必须为正数")
    options = dict(max_tokens=tokens, timeout=timeout)
    base_url = getattr(llm, "base_url", "")
    model = getattr(llm, "model", "")
    host = (urlsplit(base_url).hostname or "") if isinstance(base_url, str) else ""
    if ((host.endswith(".maas.aliyuncs.com") or host == "dashscope.aliyuncs.com")
            and (isinstance(model, str) and (model.startswith("deepseek-v4.1-flash") or model.startswith("qwen3.8")))):
        # 按用户要求保留思考能力；等待时间沿用客户端配置，不用快速模式的45秒限制打断推理。
        options.update(extra_body={"enable_thinking": True}, response_format={"type": "json_object"})
    return options






def invoke_planner(llm, instruction, payload, *, example=None, task="arrangement"):
    """直接调用一次模型，不进入 Agent 自由工具循环或隐式重试。"""
    started = perf_counter()
    options = planner_call_options(llm, task)
    messages = build_planner_messages(instruction, payload, example)
    from .planning_repair_service import record_planning_diagnostic
    record_planning_diagnostic("planner_input", task=task, payload=payload)
    # 兼容测试替身与旧客户端；真实客户端同时保留结束原因，不能把截断误判成随机格式错。
    once = getattr(type(llm), "invoke_result_once", None)
    structured = getattr(type(llm), "invoke_result", None)
    if callable(once):
        result = llm.invoke_result_once(messages, **options)
    else:
        result = llm.invoke_result(messages, max_tokens=options["max_tokens"]) if callable(structured) else None
    raw = result.content if result is not None else llm.invoke(messages, max_tokens=options["max_tokens"])
    usage = getattr(getattr(result, "raw", None), "usage", None) if result is not None else None
    record_planning_diagnostic("planner_output", task=task, elapsed_seconds=round(perf_counter()-started, 3), raw=raw[:50000], finish_reason=result.finish_reason if result else None,
        reasoning_chars=len(getattr(result, "reasoning_content", None) or "") if result else 0,
        input_chars=sum(len(message["content"]) for message in messages),
        usage=usage.model_dump() if usage is not None and callable(getattr(usage, "model_dump", None)) else None)
    if result is not None and result.finish_reason == "length":
        raise ValueError("Planner回复达到输出上限而被截断，未将残缺JSON当成完整方案")
    if not raw.strip():
        raise ValueError("Planner返回空内容")
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())


def validate_arrangement(raw, candidates, dates, aliases=None):
    """身份、日期、必去和父子重复等校验在修复前后完全一致。"""
    arrangement = Arrangement.model_validate_json(raw)
    for day in arrangement.days:
        for place in day.places:
            # 兼容旧调用方完整ID；无论哪种写法，后续都必须属于本轮完整候选池。
            place.candidate_id = (aliases or {}).get(place.candidate_id, place.candidate_id)
            place.recommended_child_ids = [(aliases or {}).get(key, key) for key in place.recommended_child_ids]
    if [d.date for d in arrangement.days] != dates:
        raise ValueError("Planner 日期缺失、重复或顺序错误")
    used = [p.candidate_id for d in arrangement.days for p in d.places]
    if len(used) != len(set(used)) or set(used) - candidates.keys():
        raise ValueError("Planner 使用了重复或候选池外的地点")
    internal_ids = [key for d in arrangement.days for p in d.places for key in p.recommended_child_ids]
    if len(internal_ids) != len(set(internal_ids)):
        raise ValueError("同一内部景点被重复安排")
    if any(c.user_choice == "required" and c.candidate_id not in used + internal_ids for c in candidates.values()):
        raise ValueError("Planner 漏掉必去地点")
    if len({candidates[key].poi_id for key in used}) != len(used):
        raise ValueError("Planner选中了指向同一地图地点的多个候选")
    if set(internal_ids) - candidates.keys() or set(internal_ids) & set(used):
        raise ValueError("内部子景点必须来自候选池且不能同时出现在独立行程项中")
    from .planner_context_service import validate_recommendation_groups
    validate_recommendation_groups(candidates, used + internal_ids)
    return arrangement


def arrange_researched_plan(request, context, llm):
    candidates = {c.candidate_id: c for c in request.candidate_places if c.is_usable_for_routing() and c.user_choice != "excluded"}
    capacities = build_day_capacities(request, context.get("transportation_option"))
    from .planner_context_service import build_planner_context
    payload, aliases = build_planner_context(request, context, candidates, capacities, Arrangement.model_json_schema())
    raw = invoke_planner(llm, ARRANGEMENT_INSTRUCTION, payload, example=INITIAL_EXAMPLE)
    dates = [c.date for c in capacities]
    try:
        arrangement = validate_arrangement(raw, candidates, dates, aliases)
    except (ValidationError, ValueError) as exc:
        from .planning_repair_service import record_planning_diagnostic
        errors = exc.errors(include_input=False) if isinstance(exc, ValidationError) else str(exc)
        record_planning_diagnostic("arrangement_schema_repair", errors=errors)
        # 只修复一次已返回的结构或约束错误；鉴权、超时和截断不会进入此分支。
        raw = invoke_planner(llm, build_repair_instruction(),
            dict(**payload, invalid_output=raw, validation_errors=errors), task="schema_repair")
        arrangement = validate_arrangement(raw, candidates, dates, aliases)
    used = [p.candidate_id for d in arrangement.days for p in d.places]
    # 从已校验的ID直接物化；不再转成名称走别名索引，也不进行第二次模糊地图查询。
    plan = TripPlan(city=request.city, start_date=request.start_date, end_date=request.end_date,
                    overall_suggestions=arrangement.overall_suggestions, days=[
        DayPlan(date=d.date, day_index=index, description=d.theme, theme=d.theme,
            transportation=request.transportation, accommodation=request.accommodation,
            hotel=_hotel_for(request, ""), attractions=[
                candidate_to_attraction(candidates[p.candidate_id], p.duration_minutes) for p in d.places])
        for index, d in enumerate(arrangement.days)])
    for day, draft_day in zip(plan.days, arrangement.days):
        day.arrangement_reason = draft_day.arrangement_reason
        day.single_place_reason = draft_day.single_place_reason
        slots = {candidates[slot.candidate_id].poi_id: slot for slot in draft_day.places}
        for attraction in day.attractions:
            slot = slots[attraction.poi_id]
            apply_internal_visit(attraction, slot, candidates, set(used))
            attraction.visit_mode = slot.visit_mode
            attraction.duration_reason = slot.duration_reason
            attraction.proposed_entry_name = slot.entry_name
            attraction.proposed_exit_name = slot.exit_name
            if slot.suitable_time != "unknown":
                attraction.suitable_time = slot.suitable_time
    return plan, raw
