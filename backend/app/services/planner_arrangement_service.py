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
from ..infrastructure.structured_output import invoke_structured, strip_nulls, structured_enabled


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
        # 句末标点先归一，否则会出现"…小吃。。已包含在…"这种双句号。
        cleaned = [detail.strip().rstrip("。；;，, ") for detail in details if detail.strip()]
        attraction.description = attraction.description.split("\n\n【内部游玩推荐】", 1)[0].rstrip("。；; ")
        attraction.description += ("\n\n【内部游玩推荐】" + "；".join(cleaned)
                                   + "。已包含在该景区建议游玩时长内。")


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


def _thinking_enabled(task: str) -> bool:
    """是否让这一步显式思考——默认全部关掉，逐任务可用环境变量恢复。

    实测（2026-12-05，deepseek-v4.1-flash + 3 天杭州，同一请求）：

    | 步骤 | 开思考 | 关思考 |
    |---|---|---|
    | 骨架分配 arrangement | 6505 token / 38.9s | 353 token / 2.5s |
    | 校验修复 repair | 2547 token / 16.7s | 209 token / 1.8s |

    两步都通过结构校验，排出的行程天数/地点数一致。它们本质是受约束的分配与
    机械修复：规则、候选和错误清单都在提示词里，思考买不到正确率，只买到等待
    和 token。若某天出现关思考修不好的复杂冲突，用 LLM_ARRANGEMENT_THINKING /
    LLM_SCHEMA_REPAIR_THINKING / LLM_LOCAL_REPAIR_THINKING 单独打开即可。
    """
    raw = (os.getenv(f"LLM_{task.upper()}_THINKING") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _api_supports_thinking_switch(llm) -> bool:
    """只有确认支持 enable_thinking 的端点才下发该参数，其他供应商不乱塞字段。"""
    base_url = getattr(llm, "base_url", "")
    model = getattr(llm, "model", "")
    host = (urlsplit(base_url).hostname or "") if isinstance(base_url, str) else ""
    return ((host.endswith(".maas.aliyuncs.com") or host == "dashscope.aliyuncs.com")
            and isinstance(model, str)
            and (model.startswith("deepseek-v4.1-flash") or model.startswith("qwen3.8")))


def _api_supports_structured(llm) -> bool:
    """上游是否实测过支持 `response_format=json_schema`。

    这是独立能力，与 `enable_thinking` 无关，只是目前实测过的端点恰好同一批
    （MaaS / DashScope 上的 deepseek-v4.1-flash、qwen3.8）。接新供应商时只改这里，
    不要因为支持思考开关就假定它支持严格 schema。
    """
    return _api_supports_thinking_switch(llm)


def _use_structured_schema(llm) -> bool:
    """只在确认支持该端点的供应商上启用结构化调用；其余仍走旧路径。"""
    return structured_enabled() and _api_supports_structured(llm)


# strict 下所有字段必现；明确给出 null 出口，避免模型靠编造来"填满"结构。
STRUCTURED_NULL_HINT = (
    "本次输出受 JSON Schema 严格约束：字段名与类型不可更改，也不要增加字段。"
    "某个字段本轮确实没有内容时填 null，不要为了满足结构而编写说明、理由或编造细节。"
)


# strict 要求每个字段都出现，模型会为用不上的字段编内容。这几个字段只在少数场景
# 才有值，直接从"传给模型的 schema"里剔除：pydantic 模型不动，默认值照旧，
# 历史数据与其它写入路径不受影响，只是本次调用不再要求模型表达它们。
_STRICT_OMIT_FIELDS = ("entry_name", "exit_name", "single_place_reason")


def _arrangement_schema():
    """骨架编排默认套 strict schema（防键名偏移），可用环境变量关掉。

    2026-12-06 真实端点对照（2 天 6 候选，关思考，输出上限 8192）：

    | 模式 | 结构合规 | 输出 token 中位 | 耗时中位 |
    |---|---|---|---|
    | json_object | 5/5 | 185 | 1.5s |
    | strict 全字段 | 4/5 | 575 | 5.0s |
    | strict + null 出口 | 4/5 | 538 | 3.1s |

    strict 更贵是因为它要求所有字段出现，模型会给可选字段编内容。既然要的是
    "键名不可能漂"，就接受这个成本，同时做两件事压注水：提示词给 null 出口，
    并把只在少数场景才有值的字段从 schema 里剔除（见 _STRICT_OMIT_FIELDS）。
    strict 只保证形状，日期、候选归属、重复等仍由 validate_arrangement 把关。
    """
    raw = (os.getenv("LLM_STRUCTURED_ARRANGEMENT") or "true").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return None
    schema = Arrangement.model_json_schema()
    for definition in (schema.get("$defs") or {}).values():
        properties = definition.get("properties")
        if not isinstance(properties, dict):
            continue
        for name in _STRICT_OMIT_FIELDS:
            if name in properties:
                properties.pop(name)
                required = definition.get("required")
                if isinstance(required, list) and name in required:
                    required.remove(name)
    return schema


def _repair_schema():
    """局部修复的结构契约，独立开关（`LLM_STRUCTURED_REPAIR=false` 退回只要合法 JSON）。

    修复轮输出的是 `ordered_place_ids` / `additional_places` / `duration_updates`，
    与骨架的 `places` 是两套协议。共用一份 schema 会被 strict 的
    `additionalProperties: false` 直接锁死成骨架格式，修复必然判废。
    """
    raw = (os.getenv("LLM_STRUCTURED_REPAIR") or "true").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return None
    from .planning_repair_service import RepairArrangement  # 延迟导入避免成环
    return RepairArrangement.model_json_schema()


def _schema_for_task(task: str):
    """按任务选结构契约；只有骨架与它的修复共用 Arrangement。"""
    return _repair_schema() if task == "local_repair" else _arrangement_schema()


def skeleton_invoke_options(llm) -> dict:
    """不走结构化编排的骨架调用（无攻略候选时）也要显式关思考。"""
    if not _api_supports_thinking_switch(llm):
        return {}
    raw = (os.getenv("LLM_SKELETON_THINKING") or "false").strip().lower()
    return {"extra_body": {"enable_thinking": raw in {"1", "true", "yes", "on"}}}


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
    if _api_supports_thinking_switch(llm):
        # 显式下发 enable_thinking：这个端点的默认值是「开」，省略参数不等于关思考。
        options.update(extra_body={"enable_thinking": _thinking_enabled(task)})
    return options






def invoke_planner(llm, instruction, payload, *, example=None, task="arrangement"):
    """直接调用一次模型，不进入 Agent 自由工具循环或隐式重试。"""
    started = perf_counter()
    options = planner_call_options(llm, task)
    messages = build_planner_messages(instruction, payload, example)
    from .planning_repair_service import record_planning_diagnostic
    record_planning_diagnostic("planner_input", task=task, payload=payload)
    # 首选用 schema 约束解码：键名与类型由解码器锁死，不再靠事后正则修补。
    # 供应商不支持该参数时，structured_output 内部会降级到 json_object / 纯文本。
    result = None
    structured_on = _use_structured_schema(llm)
    schema = _schema_for_task(task) if structured_on else None
    if structured_on:
        if schema is not None:
            # strict 要求字段全出现；给模型一个"没内容就写 null"的出口，
            # 否则它会给每个可选字段编一段话，把输出撑大三倍。
            messages[0]["content"] += "\n\n" + STRUCTURED_NULL_HINT
        call = invoke_structured(llm, messages, schema=schema,
                                 name=f"plan_{task}", mode="once", **options)
        raw = call.content
        result = call.result if not isinstance(call.result, str) else None
    else:
        # 兼容测试替身与旧客户端；真实客户端同时保留结束原因，不能把截断误判成随机格式错。
        once = getattr(type(llm), "invoke_result_once", None)
        structured = getattr(type(llm), "invoke_result", None)
        if callable(once):
            result = llm.invoke_result_once(messages, **options)
        else:
            # 只带 max_tokens 会把 timeout 和 enable_thinking 一起丢掉——这个端点省略
            # 思考参数等于开思考，兜底路径不该把 38.9s 的坑放回来。
            result = llm.invoke_result(messages, **options) if callable(structured) else None
        raw = result.content if result is not None else llm.invoke(messages, **options)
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


def _json_object(raw) -> dict:
    """取对象正文：容忍 ```json 围栏与前后杂文本，可空字段的 null 交给 pydantic 默认值。"""
    text = (raw or "").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("Planner 输出不是 JSON 对象")
    return strip_nulls(data)


def _drop_nested_places(arrangement, candidates) -> list[str]:
    """同一次编排里景区与其子景点只留一个，返回被剔除的候选 ID。

    高德 parent_poi_id 是明确归属，不按名称或距离猜包含关系（契约 6.1 节）。
    这里直接收敛而不是报错：报错会让整份规划失败，而"西湖 + 苏堤同时出现"
    完全可以在代码里确定性修正——实测两次骨架都犯这个错时，用户拿到的是
    一个 failed 任务，比多一个重复景点糟糕得多。

    必去优先：子景点是必去而父景区不是时保留子景点，避免漏掉用户要求。
    """
    selected = {candidates[p.candidate_id].poi_id: p.candidate_id
                for d in arrangement.days for p in d.places if p.candidate_id in candidates}
    drop_pois = set()
    for day in arrangement.days:
        for place in day.places:
            child = candidates.get(place.candidate_id)
            if child is None:
                continue
            parent_id = selected.get(child.parent_poi_id or "")
            if not parent_id or parent_id == place.candidate_id:
                continue
            parent = candidates.get(parent_id)
            child_required = child.user_choice == "required"
            parent_required = parent is not None and parent.user_choice == "required"
            if child_required and not parent_required:
                drop_pois.add(candidates[parent_id].poi_id)
            else:
                drop_pois.add(child.poi_id)
    dropped = []
    emptied = []
    for day in arrangement.days:
        kept = []
        for place in day.places:
            candidate = candidates.get(place.candidate_id)
            if candidate is not None and candidate.poi_id in drop_pois:
                dropped.append(place.candidate_id)
                continue
            kept.append(place)
        if day.places and not kept:
            emptied.append(day.date)
        day.places = kept
    if emptied:
        # 删空某天是"整单失败"级别的事，必须区别于普通合并单独留痕：
        # 只有看到它，才知道下游的空天补位是真被触发还是别的原因空着。
        from .planning_repair_service import record_planning_diagnostic
        record_planning_diagnostic("nested_place_emptied_day", dates=emptied, dropped=dropped)
    return dropped


def validate_arrangement(raw, candidates, dates, aliases=None):
    """身份、日期、必去和父子重复等校验在修复前后完全一致。"""
    arrangement = Arrangement.model_validate(_json_object(raw))
    for day in arrangement.days:
        for place in day.places:
            # 兼容旧调用方完整ID；无论哪种写法，后续都必须属于本轮完整候选池。
            place.candidate_id = (aliases or {}).get(place.candidate_id, place.candidate_id)
            place.recommended_child_ids = [(aliases or {}).get(key, key) for key in place.recommended_child_ids]
    if [d.date for d in arrangement.days] != dates:
        raise ValueError("Planner 日期缺失、重复或顺序错误")
    dropped = _drop_nested_places(arrangement, candidates)
    if dropped:
        from .planning_repair_service import record_planning_diagnostic
        record_planning_diagnostic("nested_place_merged", dropped=dropped)
    used = [p.candidate_id for d in arrangement.days for p in d.places]
    repeated = sorted({key for key in used if used.count(key) > 1})
    outside = sorted(set(used) - candidates.keys())
    if repeated or outside:
        # 带明细：只报"重复或候选池外"时，线上无法判断是模型编了 ID、
        # 还是候选池被筛得太小排不下，也就无法决定该改提示词还是改过滤。
        raise ValueError(
            f"Planner 使用了重复或候选池外的地点（候选池{len(candidates)}个"
            f"{'；重复' + '、'.join(repeated[:5]) if repeated else ''}"
            f"{'；池外' + '、'.join(outside[:5]) if outside else ''}）")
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
