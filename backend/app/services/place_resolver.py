"""统一的地点解析层：地名 → 地图确认过的地点（唯一实现）。

背景：打补丁、解析攻略、生成骨架三条链路此前各自复制了一份
"精确同名优先、否则取第一条"的检索逻辑，返回类型还不一致
（POIInfo / Attraction）。结果是同一件事有多个实现，改一处容易漏另外两处。

本模块只负责一件事：把名称变成可信地点。
- 不做候选池合并（candidate_pool_service 的职责）；
- 不做攻略提取与事实主张（guide_extract_service 的职责）；
- 不做运行内缓存（调用方按自己的生命周期缓存）；
- 查不到返回 None，绝不伪造坐标。

结果统一为 PlaceHit；需要哪种领域模型，由调用方显式转换。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from ..models.schemas import Attraction, Location, POIInfo
from .poi_type import is_playable_poi

# 物化地点时的默认值：检索层不知道用户想玩多久，给一个中性默认，
# 真实时长由候选数据或收尾阶段覆盖。
DEFAULT_VISIT_MINUTES = 90
SEARCHED_DESCRIPTION = "来自高德地图检索"


@dataclass(frozen=True)
class PlaceHit:
    """一次成功的地点解析结果。

    不变式：能构造出 PlaceHit，就一定拿到了坐标与地图 POI ID；
    没有坐标的"查到"不算查到，避免后续生成无坐标景点。
    """

    name: str
    poi_id: str
    location: Location
    address: str = ""
    category: str = ""
    city_name: str = ""
    type_code: str = ""
    parent_poi_id: str = ""
    tel: Optional[str] = None
    amap_average_cost: Optional[float] = None
    exact: bool = False  # 地图标准名与查询名是否完全一致

    @classmethod
    def from_poi(cls, poi: Any, *, exact: bool) -> Optional["PlaceHit"]:
        """从地图地点构造；缺坐标视为未命中（返回 None），不降级成无坐标地点。"""
        location = getattr(poi, "location", None)
        if location is None:
            return None
        return cls(
            name=str(getattr(poi, "name", "") or ""),
            poi_id=str(getattr(poi, "id", "") or ""),
            location=location,
            address=str(getattr(poi, "address", "") or ""),
            category=str(getattr(poi, "type", "") or ""),
            city_name=str(getattr(poi, "city_name", "") or ""),
            type_code=str(getattr(poi, "type_code", "") or ""),
            parent_poi_id=str(getattr(poi, "parent_poi_id", "") or ""),
            tel=getattr(poi, "tel", None),
            amap_average_cost=getattr(poi, "amap_average_cost", None),
            exact=exact,
        )

    def to_poi_info(self) -> POIInfo:
        """还原为地图 POI，供需要原始字段的调用方（如打补丁时的候选解析）。"""
        return POIInfo(
            id=self.poi_id,
            name=self.name,
            type=self.category,
            city_name=self.city_name,
            type_code=self.type_code,
            parent_poi_id=self.parent_poi_id,
            address=self.address,
            location=self.location,
            tel=self.tel,
            amap_average_cost=self.amap_average_cost,
        )

    def to_attraction(
        self,
        *,
        visit_duration: int = DEFAULT_VISIT_MINUTES,
        description: str = SEARCHED_DESCRIPTION,
    ) -> Attraction:
        """物化为行程景点；坐标与名称均以地图数据为准。"""
        return Attraction(
            name=self.name,
            address=self.address,
            location=self.location,
            visit_duration=visit_duration,
            description=description,
            category=self.category or "景点",
            poi_id=self.poi_id,
            amap_average_cost=self.amap_average_cost,
        )


def resolve_place(name: str, city: str, *, citylimit: bool = True,
                  prefer_playable: bool = False) -> Optional[PlaceHit]:
    """按名称在指定城市解析地点。

    规则保持既有行为：名称完全一致优先，其次取第一条结果。
    检索异常与空结果都按"没查到"处理——地图故障不能被当成"确认存在"。

    prefer_playable=True 时只接受类别可游玩的条目（见 poi_type）：
    高德同名结果里常有"道路名/公交站/同名公司"排在前面，攻略提取若取第一条，
    会把"河坊街"解析成 `190301 道路名`、把"苏州园林项目部"当景点。
    通用解析（打补丁、酒店回查）保持默认，不改变既有行为。
    """
    if not name or not city:
        return None
    try:
        from .amap_service import AmapService

        results = AmapService().search_poi(name, city, citylimit)
    except Exception:
        return None
    if not results:
        return None
    exact = next((poi for poi in results if getattr(poi, "name", None) == name), None)
    if prefer_playable:
        ordered = ([exact] if exact is not None else []) + [poi for poi in results if poi is not exact]
        for poi in ordered:
            if is_playable_poi(poi):
                return PlaceHit.from_poi(poi, exact=poi is exact)
        # 一个合格条目都没有：当作没查到，不拿路名或公司冒充景点。
        return None
    return PlaceHit.from_poi(exact if exact is not None else results[0], exact=exact is not None)
