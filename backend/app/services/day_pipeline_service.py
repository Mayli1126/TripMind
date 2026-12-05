"""日编排管线（产品化计划 8.1/8.2 节，阶段 1 批 2）。

把 generate_plan 的"单次 LLM 大 JSON"拆成三步：
1. build_day_capacities —— 确定性容量模型：按首末日交通/节奏算每天可用分钟数
   与建议景点数，并保证每天至少 1 个景区或轻量打卡点；
2. generate_skeleton —— LLM 只输出"每日地点名称骨架"（含主题/酒店名），
   不含坐标/价格/开放时间——杜绝 LLM 编造事实类字段；
3. materialize_skeleton —— 确定性物化：名称→已校准候选优先→高德检索回填，
   查不到的丢弃并记 warning（不伪造坐标）；酒店按档次估价；只提供游玩与交通安排。

任何一步失败抛 DayPipelineError，由调用方回退旧的单次大 JSON 路径。
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

from ..models.candidate import CandidatePlace
from ..harness.context import (_DAY_REGENERATE_PROMPT, _SKELETON_PROMPT,
                            build_day_regenerate_prompt, build_places_digest,
                            build_skeleton_prompt)
from ..models.schemas import Attraction, DayPlan, Hotel, TripPlan, TripRequest
from .hotel_factory import build_hotel
from .place_resolver import resolve_place

# 酒店档次 -> 每晚估价（元）；预算为确定性计算，估价口径集中在此
_HOTEL_NIGHTLY_ESTIMATE = {
    "经济型酒店": 300,
    "民宿": 280,
    "舒适型酒店": 500,
    "高档型酒店": 800,
    "豪华型酒店": 1200,
    "豪华酒店": 1500,
}

# 节奏 -> 建议景点数修正（最低 3 个打卡点之上的上限修正）
_PACE_COUNT_ADJUST = {"relaxed": 0, "balanced": 1, "intensive": 2}
_MIN_PLACES_PER_DAY = 1

# 每个景点的平均占用（分钟）：游览 90 + 市内通勤 60
_MINUTES_PER_PLACE = 150
# 每日游玩加交通的参考总量，不代表固定出门与结束钟点，也不作为删点上限。
_PACE_MINUTES = {"relaxed": 360, "balanced": 480, "intensive": 600}


class DayPipelineError(Exception):
    """日编排管线失败（骨架解析/物化匹配率过低等），调用方回退旧路径。"""


# DayCapacity 已迁入 models/schemas（数据契约归位）；此处 re-export 保持
# 既有 `from .day_pipeline_service import DayCapacity` 用法兼容。
from ..models.schemas import DayCapacity


@dataclass
class DaySkeleton:
    """LLM 产出的单日骨架（只有名称与主题，无事实类字段）。"""

    date: str
    theme: str = ""
    place_names: list[str] = field(default_factory=list)
    hotel_name: str = ""


# ---------------------------------------------------------------------------
# 第一步：容量模型（确定性）
# ---------------------------------------------------------------------------

def build_day_capacities(
    request: TripRequest, transportation_option: Any = None
) -> list[DayCapacity]:
    """提供每日总时长参考；只有用户明确填写的钟点才进入约束说明。"""
    start = date.fromisoformat(request.start_date)
    available = _PACE_MINUTES.get(request.pace, 480)
    result = []
    for index in range(request.travel_days):
        notes = ["游玩和交通总时长参考，不是固定时间窗口，不含用餐"]
        if index == 0 and request.arrival_time:
            notes.append(f"用户填写抵达时间{request.arrival_time}，需预留抵达接驳")
        if index == request.travel_days - 1 and request.return_departure_time:
            notes.append(f"用户填写返程时间{request.return_departure_time}，需自行预留接驳与进站")
        result.append(DayCapacity(
            date=(start + timedelta(days=index)).isoformat(), day_index=index,
            available_minutes=available, suggested_count_min=1,
            suggested_count_max=min(5, max(1, available // _MINUTES_PER_PLACE + _PACE_COUNT_ADJUST.get(request.pace, 0))),
            note="；".join(notes)))
    return result


# ---------------------------------------------------------------------------
# 第二步：骨架生成（LLM，只出名称）
# ---------------------------------------------------------------------------

# 债 10：提示词版本对账。修改 _SKELETON_PROMPT 正文时必须同步把
# prompt_templates.PROMPT_VERSIONS 里的 day_skeleton +1。
from .prompt_templates import PROMPT_VERSIONS as _PROMPT_VERSIONS

_SKELETON_PROMPT_VERSION = _PROMPT_VERSIONS["day_skeleton"]






def parse_skeleton(raw: str, capacities: list[DayCapacity]) -> tuple[list[DaySkeleton], str]:
    """解析骨架 JSON；校验日期与容量，失败抛 DayPipelineError。"""
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise DayPipelineError("骨架输出中未找到 JSON")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise DayPipelineError(f"骨架 JSON 解析失败：{exc}") from exc

    raw_days = data.get("days") or []
    if not isinstance(raw_days, list) or not raw_days:
        raise DayPipelineError("骨架缺少 days 列表")

    by_date = {c.date: c for c in capacities}
    skeletons: list[DaySkeleton] = []
    for item in raw_days:
        if not isinstance(item, dict):
            continue
        day_date = str(item.get("date") or "").strip()
        capacity = by_date.get(day_date)
        if capacity is None:
            raise DayPipelineError(f"骨架日期 {day_date!r} 不在行程范围内")
        places = [str(p).strip() for p in (item.get("places") or []) if str(p).strip()]
        # 景点数量只作建议；游览与交通时长在收尾检查，不能静默截断用户行程。
        if len(places) < capacity.suggested_count_min:
            raise DayPipelineError(
                f"{day_date} 骨架只有 {len(places)} 个地点，"
                f"少于最低 {capacity.suggested_count_min} 个"
            )
        skeletons.append(DaySkeleton(
            date=day_date,
            theme=str(item.get("theme") or "").strip(),
            place_names=places,
            hotel_name=str(item.get("hotel_name") or "").strip(),
        ))

    if len({s.date for s in skeletons}) != len(skeletons):
        raise DayPipelineError("骨架日期重复")
    if len(skeletons) != len(capacities):
        raise DayPipelineError(f"骨架天数 {len(skeletons)} 与行程 {len(capacities)} 天不一致")
    return skeletons, str(data.get("overall_suggestions") or "").strip()


# ---------------------------------------------------------------------------
# 第三步：物化（确定性回填）
# ---------------------------------------------------------------------------

def _candidate_index(candidates: list[CandidatePlace]) -> dict[str, CandidatePlace]:
    """候选索引：标准名与别名都映射到候选（名称包含归并由 CandidatePool 语义保证）。"""
    from .candidate_pool_service import normalize_name

    index: dict[str, CandidatePlace] = {}
    for candidate in candidates:
        if candidate.user_choice == "excluded":
            continue
        for name in [candidate.canonical_name, *candidate.aliases]:
            key = normalize_name(name)
            if key and key not in index:
                index[key] = candidate
    return index


def _search_poi(name: str, city: str) -> Optional[Attraction]:
    """高德检索物化：查不到返回 None（不伪造）。

    检索与"精确同名优先"规则在 place_resolver 统一实现；这里只做物化转换，
    同时保留函数名作为测试与调用方的最小接缝。
    """
    hit = resolve_place(name, city)
    return hit.to_attraction() if hit is not None else None


def candidate_to_attraction(candidate: CandidatePlace, duration_minutes: int | None = None) -> Attraction:
    """已核验候选直接物化，不再搜索或让模型生成坐标。"""
    if not candidate.is_usable_for_routing():
        raise ValueError("候选尚未完成地点核验")
    # 介绍是给用户看的：只放推荐理由，网页原文（"资料依据："）不进卡片——
    # 出处仍然保留在 match_evidence 和 recommendation_sources 里，来源区能查。
    from .text_clean import clean_description, clean_reason
    reasons = [clean_reason(reason) for reason in candidate.recommendation_reasons]
    primary = [reason for reason in reasons if reason and not reason.startswith("资料依据：")]
    description = clean_description("；".join(primary[:2])) or clean_description(reasons[0] if reasons else "")
    return Attraction(name=candidate.canonical_name, address=candidate.address, location=candidate.location,
        visit_duration=duration_minutes if duration_minutes is not None else candidate.suggested_duration_minutes,
        description=description or "来自核验候选",
        category=candidate.category, poi_id=candidate.poi_id,
        suitable_time=candidate.suitable_time,
        match_evidence=candidate.match_evidence, parent_poi_id=candidate.parent_poi_id,
        recommendation_sources=[url for url in candidate.source_refs if url.startswith(("https://", "http://"))])


def _materialize_place(
    name: str,
    city: str,
    candidate_index: dict[str, CandidatePlace],
) -> tuple[Optional[Attraction], str]:
    """单个地点物化：候选直取 -> 高德检索。返回 (景点, 来源说明|失败原因)。"""
    from .candidate_pool_service import normalize_name

    candidate = candidate_index.get(normalize_name(name))
    if candidate is not None and candidate.is_usable_for_routing():
        return candidate_to_attraction(candidate), "攻略候选"
    found = _search_poi(name, city)
    if found is not None:
        return found, "高德检索"
    return None, "无法确认位置"


def _hotel_for(request: TripRequest, hotel_name: str) -> Optional[Hotel]:
    """骨架里的酒店名只是"模型提名"，地址与坐标一律不填，等候选对账阶段再核实。

    以前这里会把城市名塞进地址，让占位酒店看起来像一个确定的住址；
    现在宁可留空，也不让用户以为已经选好了酒店。
    构造统一走 build_hotel 工厂（债 6）：source 三档口径只在工厂里出现，
    本地不再手写 Hotel(...)，避免漏标或私自携带坐标。
    """
    nightly = _HOTEL_NIGHTLY_ESTIMATE.get(request.accommodation, 500)
    return build_hotel(
        accommodation=request.accommodation, nightly=nightly, name=(hotel_name or "").strip()
    )


_HOTEL_WARNING_PREFIX = "【住宿核实】"


def hotel_verification_warnings(plan: TripPlan) -> list[str]:
    """汇总未核实的住宿，阻止"模型提名"被当成已确认酒店。

    放在日管线模块是因为酒店候选服务依赖这里的档次估价常量，
    反向导入会成环；两处调用方都能直接拿到这个纯函数。
    """
    named = sorted({d.hotel.name for d in plan.days if d.hotel and d.hotel.source == "model_named"})
    placeholders = [d.date for d in plan.days if d.hotel and d.hotel.source == "budget_placeholder"]
    warnings: list[str] = []
    if named:
        warnings.append(
            _HOTEL_WARNING_PREFIX + "以下住宿由模型提名，未能在地图核实，地址与坐标均未提供，预订前请自行确认："
            + "、".join(named)
        )
    if placeholders:
        warnings.append(
            _HOTEL_WARNING_PREFIX + "行程中部分日期只有按档次预留的住宿预算，尚未选定具体酒店。"
        )
    return warnings


def refresh_hotel_warnings(plan: TripPlan) -> None:
    """替换（而不是追加）住宿提示，避免多轮对账后留下过时的酒店名。"""
    plan.warnings = [w for w in plan.warnings if not w.startswith(_HOTEL_WARNING_PREFIX)]
    plan.warnings.extend(hotel_verification_warnings(plan))


def materialize_skeleton(
    request: TripRequest,
    skeletons: list[DaySkeleton],
    overall_suggestions: str,
) -> TripPlan:
    """骨架 -> TripPlan：地点逐个物化（候选优先/高德兜底），匹配率过低整体失败回退。

    阈值 60%：物化成功率低于该值说明骨架里的名称大面积无法落到地图，
    多半是 LLM 发明了地点，此时回退旧路径比交付残缺行程更安全。
    """
    candidate_index = _candidate_index(list(request.candidate_places or []))

    # 并发物化（4 路，与 POI 校准同模式）
    jobs = [(name, skeleton) for skeleton in skeletons for name in skeleton.place_names]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda job: (job[0], job[1], *_materialize_place(job[0], request.city, candidate_index)), jobs)
        )

    attractions_by_day: dict[str, list[Attraction]] = {s.date: [] for s in skeletons}
    dropped: list[str] = []
    for name, skeleton, attraction, outcome in results:
        if attraction is None:
            dropped.append(f"{skeleton.date}「{name}」{outcome}")
        else:
            attractions_by_day[skeleton.date].append(attraction)

    sparse_days = [
        skeleton.date for skeleton in skeletons
        if len(attractions_by_day[skeleton.date]) < _MIN_PLACES_PER_DAY
    ]
    if sparse_days:
        raise DayPipelineError(
            "地图物化后以下日期没有有效游览地点：" + "、".join(sparse_days)
        )

    total = len(jobs)
    matched = total - len(dropped)
    if total == 0 or matched / total < 0.6:
        raise DayPipelineError(
            f"骨架地点物化率过低（{matched}/{total}），疑似存在编造地点"
        )

    plan = TripPlan(
        city=request.city,
        start_date=request.start_date,
        end_date=request.end_date,
        days=[],
        overall_suggestions=overall_suggestions or "按你的偏好编排的逐日行程。",
    )
    for skeleton in skeletons:
        plan.days.append(DayPlan(
            date=skeleton.date,
            day_index=_date_index(request, skeleton.date),
            description=skeleton.theme or "行程日",
            transportation="公共交通",
            accommodation=request.accommodation,
            attractions=attractions_by_day[skeleton.date],
            meals=[],
            hotel=_hotel_for(request, skeleton.hotel_name),
        ))
    if dropped:
        plan.warnings.append("以下地点无法在地图确认，已从行程中移除：" + "；".join(dropped))
    plan.warnings.append("本行程由日编排管线生成：地点坐标全部来自地图数据。")
    refresh_hotel_warnings(plan)
    return plan


def _date_index(request: TripRequest, day_date: str) -> int:
    start = date.fromisoformat(request.start_date)
    return (date.fromisoformat(day_date) - start).days


# ---------------------------------------------------------------------------
# 单日重排（regenerate_days 逃生舱）：提示词 / 解析 / 物化三个纯函数，
# LLM 调用与编排由 revision_graph.regenerate_days_node 负责，本模块保持无 IO。
# ---------------------------------------------------------------------------

# 债 10：提示词版本对账。修改 _DAY_REGENERATE_PROMPT 正文时必须同步把
# prompt_templates.PROMPT_VERSIONS 里的 day_regenerate +1。
_DAY_REGENERATE_PROMPT_VERSION = _PROMPT_VERSIONS["day_regenerate"]




def parse_single_day_skeleton(raw: str, capacity: DayCapacity) -> DaySkeleton:
    """解析单日骨架输出；日期必须对得上目标日，失败抛 DayPipelineError。"""
    skeletons, _ = parse_skeleton(raw, [capacity])
    return skeletons[0]


def materialize_single_day(
    request: TripRequest,
    skeleton: DaySkeleton,
    old_day: Any,
    keep_stable_ids: list[str] | None = None,
) -> DayPlan:
    """单日骨架 -> 新 DayPlan：候选直取/高德兜底，保留标记按名称找回原 stable_id。

    与整计划物化不同：失败地点丢弃并告警（单日重排允许局部缺失），
    但全部物化失败抛 DayPipelineError 整体回退。
    """
    candidate_index = _candidate_index(list(request.candidate_places or []))
    attractions: list[Attraction] = []
    dropped: list[str] = []
    for name in skeleton.place_names:
        attraction, outcome = _materialize_place(name, request.city, candidate_index)
        if attraction is None:
            dropped.append(f"「{name}」{outcome}")
        else:
            attractions.append(attraction)
    if not attractions:
        raise DayPipelineError("重新安排的地点全部无法在地图确认，已保留原安排：" + "；".join(dropped))

    # 身份找回：新一天中与旧一天同名（归一化）的景点继承旧 stable_id，
    # 使 diff 仍视其为"保留"而非"移除+新增"——即使它没有被点名保留。
    # 时长不继承：重排语义下由骨架重新决定节奏，只保留身份。
    from .candidate_pool_service import normalize_name as _normalize

    old_ids_by_name: dict[str, str] = {}
    for old_attraction in old_day.attractions:
        if old_attraction.stable_id and old_attraction.name:
            old_ids_by_name.setdefault(_normalize(old_attraction.name), old_attraction.stable_id)
    for attraction in attractions:
        if not attraction.stable_id:
            old_id = old_ids_by_name.get(_normalize(attraction.name))
            if old_id:
                attraction.stable_id = old_id

    return DayPlan(
        date=old_day.date,
        day_index=old_day.day_index,
        description=skeleton.theme or old_day.description,
        transportation=old_day.transportation,
        accommodation=old_day.accommodation,
        attractions=attractions,
        meals=list(old_day.meals),  # 餐饮沿用原安排，收尾阶段不重排餐饮
        hotel=old_day.hotel,
        pace=old_day.pace,
        preferred_start_time=old_day.preferred_start_time,
    )
