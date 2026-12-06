"""无攻略选点的入口与核验边界。

提名实现见 `place_nomination_service`（模型提名 → 逐个高德校验）。本模块保留：

- `research_tourism`：规划图与补搜共用的稳定入口，返回形状不变；
- `bind_researched_request` / `enforce_researched_plan`：候选归属与身份校验；
- 城市与名称归一化的小函数（`route_anchor_service` 也依赖）。

坐标、地址、类别码和父子关系一律以高德返回为准；模型提名不等于事实核实。
"""
from __future__ import annotations

import re

from ..models.candidate import CandidatePlace
from .candidate_pool_service import normalize_name


class TourismResearchError(RuntimeError):
    """选点依据不足时停止，禁止悄悄退回模型随意补点。"""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def _city_name(value: str) -> str:
    """只消除行政后缀，不使用包含关系，避免把相邻城市误认成同城。"""
    return re.sub(r"(特别行政区|自治州|地区|市)$", "", value.strip())


def _place_name(value: str, city: str) -> str:
    """只移除可解释的名称修饰，保留分园、道路、行政区等区分信息。"""
    name = normalize_name(value)
    prefix = normalize_name(_city_name(city))
    if prefix and name.startswith(prefix):
        without_city = name[len(prefix):].removeprefix("市")
        # 北京坊等名字移除城市后只剩单字，不能把单字作为匹配依据。
        if len(without_city) >= 2:
            name = without_city
    name = name.replace("国家湿地公园", "湿地")
    suffix = r"(国家考古遗址公园|遗址公园|风景名胜区|旅游景区|风景区|茶文化村|博物院|博物馆|公园|景区)$"
    core = re.sub(suffix, "", name)
    # “国家博物馆→国家”“城市公园→城市”不能成为通用别名。
    return core if len(core) >= 2 and core not in {"国家", "中国", "城市", "中央", "人民"} else name


def _scenic_parent_name(name):
    parts = re.split(r"[-－—]", name, maxsplit=1)
    if len(parts) == 2 and any(word in parts[0] for word in ("风景名胜区", "风景区", "景区", "公园")):
        return parts[0].strip(), parts[1].strip()
    return "", ""


def research_tourism(request, llm=None, amap=None, *, supplement_context=None):
    """无攻略选点入口：模型提名 + 逐个高德校验，返回核验过的候选池。

    保留这个名字与返回形状，规划图和补搜不用跟着改；第二个位置参数从 `search`
    换成 `llm`，调用方全部用关键字传，历史替身不受影响。
    """
    from . import place_nomination_service as nomination

    try:
        candidates = nomination.nominate_candidates(
            request, llm=llm, amap=amap, supplement_context=supplement_context)
    except nomination.NominationError as exc:
        raise TourismResearchError(str(exc), exc.details) from None
    # 不再返回逐日草案：日期分配本来就是 Planner 的事。
    return candidates, ""


def bind_researched_request(request, context):
    """仅给本轮编排绑定核验候选，不把系统选点伪装成用户指定的必去地点。"""
    if context.get("tourism_error"):
        raise TourismResearchError(context["tourism_error"], context.get("tourism_error_details"))
    if "tourism_candidates" not in context:
        return request
    return request.model_copy(update={"candidate_places": [CandidatePlace.model_validate(c) for c in context["tourism_candidates"]]})


def enforce_researched_plan(plan, candidates, allow_empty_dates=()):
    """生成和最终收尾各检查一次；名称、坐标和来源都回绑地图核验结果。

    `allow_empty_dates` 是"已经试过补位仍补不出来"的日期：这类空天交付出行并带明确
    提示，比整单失败好；不在名单里的空天仍然判死，占位行程绝不交付。
    """
    index = {}
    by_poi = {}
    empty = {day.date for day in plan.days if not day.attractions}
    if plan.is_fallback or not plan.days or empty - set(allow_empty_dates):
        raise TourismResearchError("联网行程未通过完整性核验，未交付占位行程")
    for item in candidates:
        candidate = CandidatePlace.model_validate(item)
        by_poi[candidate.poi_id] = candidate
        for name in [candidate.canonical_name, *candidate.aliases]:
            index.setdefault(normalize_name(name), {})[candidate.poi_id] = candidate
    for day in plan.days:
        for attraction in day.attractions:
            # 已有地图ID必须以身份为准；无ID的历史草案只能使用唯一名称匹配。
            matches = index.get(normalize_name(attraction.name), {})
            candidate = by_poi.get(attraction.poi_id) if attraction.poi_id else (
                next(iter(matches.values())) if len(matches) == 1 else None)
            if candidate is None or not candidate.is_usable_for_routing():
                raise TourismResearchError("行程出现候选池以外的地点，已阻止交付未经核实的选点")
            if normalize_name(attraction.name) not in {normalize_name(n) for n in [candidate.canonical_name, *candidate.aliases]}:
                raise TourismResearchError("行程地点名称与地图ID不一致，已阻止身份错配")
            attraction.name = candidate.canonical_name
            attraction.poi_id = candidate.poi_id
            attraction.location = candidate.location
            attraction.recommendation_sources = [url for url in candidate.source_refs if url.startswith(("https://", "http://"))]
            attraction.match_evidence = candidate.match_evidence
            attraction.parent_poi_id = candidate.parent_poi_id
    from .planner_context_service import validate_recommendation_groups
    try:
        validate_recommendation_groups(by_poi, [a.poi_id for d in plan.days for a in d.attractions])
    except ValueError as exc:
        raise TourismResearchError(str(exc)) from exc
    # 只依据地图父级ID确认包含；靠近、同篇文章或名称相似都不能证明父子关系。
    selected = {a.poi_id: a for d in plan.days for a in d.attractions}
    for day in plan.days:
        for attraction in day.attractions:
            parent = selected.get(attraction.parent_poi_id)
            if parent and parent.poi_id != attraction.poi_id:
                note = f"「{attraction.name}」属于「{parent.name}」，当前分别列出；请确认父景区的游览内容，避免重复计算时间和门票。"
                if note not in plan.warnings:
                    plan.warnings.append(note)
