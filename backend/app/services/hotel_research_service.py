"""固定流程酒店检索：一次高德请求，无模型、无详情追查、无自动重试。

地图只提供酒店地点，不能据此声称入住日期有库存或把人均消费当房价。
"""
from __future__ import annotations

import json
import re

from ..infrastructure.task_trace import span
from ..models.schemas import Hotel
from .amap_service import AmapService
from .candidate_pool_service import normalize_name
from .day_pipeline_service import _HOTEL_NIGHTLY_ESTIMATE, refresh_hotel_warnings
from .hotel_factory import build_hotel
from .route_optimizer import RouteOptimizer

# 名称包含归并的长度下限：太短的子串容易把"南京饭店"并进"南京饭店公寓"
_MIN_HOTEL_NAME_LEN = 2
# 同名但不同业态的干扰词：包含关系命中这些词时不做归并
_HOTEL_FALSE_POSITIVE_TOKENS = ("公寓", "住宅", "停车场", "售楼", "写字楼", "办公楼", "宿舍")
# ---------------------------------------------------------------------------
# 住宿业态判定（债 8：以前是两份各自维护的关键词表 + 内联硬编码 "10"）。
# research_hotels 的检索过滤和 _is_accommodation 的回查判定必须用同一份口径，
# 否则"检索认得、回查不认"会出现同名酒店回查失败、退化成"附近随便一家"。
# ---------------------------------------------------------------------------
# 高德 POI 大类码：住宿类以 "10" 开头。提成常量并注明出处（高德分类编码表），
# 避免再出现裸写 startswith("10") 让人猜含义。
AMAP_ACCOMMODATION_TYPE_PREFIX = "10"
# 住宿业态关键词：类型码不匹配时按名称/业态兜底。
# 注意"青年旅舍"含"旅舍"不含"旅馆"，必须单独收录，否则只能靠 10 码兜底，
# 上游类型码缺失时会被误判成非住宿（历史上"度假村/招待所"就是这么漏的）。
_ACCOMMODATION_TOKENS = ("酒店", "宾馆", "民宿", "旅馆", "旅舍", "客栈", "度假村", "招待所")


def _is_accommodation_type(type_code: str, type_text: str, name: str = "",
                           allow_name_fallback: bool = True) -> bool:
    """统一的三段式住宿判定：类型码优先，其次业态文字，名称兜底可关闭。

    三处调用方共用这一份口径，避免"每个入口自己再写一份白名单"。
    - 检索过滤（research_hotels）传 allow_name_fallback=False：检索结果里
      名称含"酒店"的餐馆/公司太多，只认类型码和业态文字（与历史行为一致）；
    - 回查判定（_is_accommodation）保持名称兜底：按名字回查时结果集很小，
      且历史行为就允许"类型缺失但名字确实是酒店"的命中。
    """
    if str(type_code or "").startswith(AMAP_ACCOMMODATION_TYPE_PREFIX):
        return True
    text = str(type_text or "")
    if text:
        # 有业态文字就以文字为准："XX酒店中餐厅"名称像酒店，业态是餐饮
        return any(token in text for token in _ACCOMMODATION_TOKENS)
    if not allow_name_fallback:
        return False
    return any(token in str(name or "") for token in _ACCOMMODATION_TOKENS)


def _city(value):
    return re.sub(r"(特别行政区|自治州|地区|市)$", "", value.strip())


def research_hotels(request, amap=None):
    """最多取五家有坐标的同城酒店；网络异常直接降级，不回到酒店 Agent。"""
    amap = amap or AmapService()
    keyword = "民宿" if request.accommodation == "民宿" else "酒店"
    nightly = _HOTEL_NIGHTLY_ESTIMATE.get(request.accommodation, 500)
    try:
        with span("hotel_research", "bounded_search"):
            # 直接接口保留坐标，避免 MCP 文本检索后再逐家查详情。
            # 请求沿用全局高德并发/限速保护，只允许一次 HTTP 尝试。
            pois = amap.search_hotel_pois(keyword, request.city)
    except Exception:
        return [], "酒店地点检索暂不可用，住宿仅按所选档次预留预算，酒店待确认。"
    hotels = []
    seen = set()
    for poi in pois:
        if not poi.id or poi.id in seen or _city(poi.city_name) != _city(request.city):
            continue
        # 住宿过滤走统一判定函数：以前这里内联了一份独立关键词表（缺"度假村/
        # 招待所"），与回查判定口径不一致——检索能找到的酒店回查时反而不认。
        # 名称兜底在检索场景关闭，保持历史过滤强度不变。
        if not _is_accommodation_type(poi.type_code, poi.type, allow_name_fallback=False):
            continue
        if any(w in poi.name + poi.type for w in ("停车场", "售楼", "用品", "管理公司", "公寓住宅")):
            continue
        seen.add(poi.id)
        # 债 6：统一走工厂构造，source=map_verified 只由工厂根据 poi_id 推导。
        hotels.append(build_hotel(
            accommodation=request.accommodation, nightly=nightly,
            name=poi.name, address=poi.address, location=poi.location, poi_id=poi.id,
            price_note="按住宿偏好预留预算，未核实酒店星级、房型、实时房价或库存",
        ))
        if len(hotels) == 5:
            break
    warning = None if hotels else "未找到可核对的同城酒店，住宿仅预留档次预算，酒店待确认。"
    return hotels, warning


def hotels_digest(hotels):
    """给旧编排入口提供短资料，不再让模型把酒店数据扩写成长期介绍。"""
    return json.dumps([{"name": h.name, "address": h.address, "poi_id": h.poi_id,
                        "location": h.location.model_dump() if h.location else None}
                       for h in hotels], ensure_ascii=False, separators=(",", ":")) if hotels else "酒店地点暂不可用，不能编造具体酒店。"


def match_hotel(name, hotels):
    """把模型提名的酒店名对到已核实候选：归一化全等优先，其次包含关系。

    只在名称层面判断，不做语义相似；对不上就返回 None，由调用方显式降级，
    绝不用"看起来差不多"糊过去。
    """
    target = normalize_name(name)
    if len(target) < _MIN_HOTEL_NAME_LEN:
        return None
    for hotel in hotels:
        if normalize_name(hotel.name) == target:
            return hotel
    for hotel in hotels:
        other = normalize_name(hotel.name)
        if len(other) < _MIN_HOTEL_NAME_LEN:
            continue
        if any(token in other or token in target for token in _HOTEL_FALSE_POSITIVE_TOKENS):
            continue
        if other in target or target in other:
            return hotel
    return None


def _is_accommodation(hit) -> bool:
    """地图结果是否属于住宿业态；判定口径统一在 _is_accommodation_type。

    保留函数名作为测试与调用方的最小接缝（tests/test_hotel_research.py 直接引用）。
    """
    return _is_accommodation_type(hit.type_code, hit.category, hit.name)


def resolve_named_hotel(name, city, accommodation, nightly):
    """模型提名的酒店名回地图核实一次，换回真实地址与坐标。

    以前这里只有"保留假名字"和"换成最近一家"两个选项；能查到就不该丢掉
    用户看到的酒店名——但要确认它真的是住宿业态，不能把同名餐馆当地址。
    """
    from .place_resolver import resolve_place

    hit = resolve_place(name, city)
    if hit is None or not _is_accommodation(hit):
        return None
    # 债 6：统一走工厂构造。房价仍按档次预留——故意不接 amap_average_cost：
    # 那是"人均消费"，拿它乘人数会变成双倍房费，与"高德人均不等于房价"的
    # 预算口径冲突。
    return build_hotel(
        accommodation=accommodation, nightly=nightly,
        name=hit.name, address=hit.address, location=hit.location, poi_id=hit.poi_id,
        price_note="酒店地点已在地图核实；房价仍按档次预留，未核实房型、库存或实时报价",
    )


def bind_hotels_to_plan(plan, request, candidates):
    """把已检索地点回填计划：名称归一化对账，对不上就显式降级，不伪装成已核实。

    旧实现用精确相等匹配模型提名的酒店名，"金陵饭店（新街口店）"对不上
    "金陵饭店"就整段退化成"离景点最近那家"，名字差一个字位置差十公里。
    """
    hotels = [Hotel.model_validate(h) for h in candidates]
    nightly = _HOTEL_NIGHTLY_ESTIMATE.get(request.accommodation, 500)
    chosen = None
    if hotels:
        locations = [a.location for day in plan.days for a in day.attractions if a.location]
        # 没有任何已定位景点时退化为候选首项，避免 sum() 为空后随机选一家
        chosen = (min(hotels, key=lambda h: sum(RouteOptimizer.distance(h.location, p) for p in locations))
                  if locations else hotels[0])
    unmatched: list[str] = []
    resolved: dict[str, Hotel | None] = {}
    for day in plan.days:
        current = day.hotel
        proposed = (current.name or "").strip() if current else ""
        if current is not None and current.source == "map_verified":
            continue  # 已经是核实过的候选，重复回填只会丢字段
        selected = match_hotel(proposed, hotels) if proposed else None
        if selected is None and proposed:
            # 候选里没有这个名字时，用它回地图核实一次；同批次同名酒店只查一次，
            # 否则三天同一家酒店会发三次请求。
            if proposed not in resolved:
                resolved[proposed] = resolve_named_hotel(
                    proposed, request.city, request.accommodation, nightly
                )
            selected = resolved[proposed]
        if selected is None and chosen is not None:
            if proposed:
                unmatched.append(proposed)
            selected = chosen
        if selected is not None:
            day.hotel = selected.model_copy(deep=True)
            day.hotel.estimated_cost = selected.estimated_cost or nightly
            day.hotel.price_policy = "budget_only"
            continue
        # 同城一家真实候选都没有：保留模型提名的名字，但抹掉地址并标未核实。
        # 债 6：构造走工厂——有名字标 model_named，没名字自动落到预算占位。
        day.hotel = build_hotel(
            accommodation=request.accommodation, nightly=nightly, name=proposed
        )
    if unmatched:
        plan.warnings.append(
            "以下酒店名未能在同城已核实酒店中找到，已改用行程附近的已核实酒店："
            + "、".join(dict.fromkeys(unmatched))
        )
    refresh_hotel_warnings(plan)
