"""Hotel 对象统一构造工厂（债 6）。

此前 Hotel 在 5 个地方直接构造：day_pipeline_service._hotel_for、
hotel_research_service.research_hotels / resolve_named_hotel /
bind_hotels_to_plan 兜底分支、fallback_plan_service 离线模板。
每处自己决定 source 与价格口径——再加一种来源（比如以后接真实房价）
就要改五处，最容易漏标 source；一漏标，"模型编的名字"就会以
map_verified 的面目混进计划，回到"假酒店长得像真的"的老问题。

收敛规则：全项目只有本文件允许决定 Hotel.source，按数据完备度分三档——
- 传了 poi_id            → map_verified：地点已在高德核实（房价仍按档次预留）；
- 只有模型提名的名字      → model_named：地址/坐标/POI 一律留空，等对账阶段回查；
- 什么都没有             → budget_placeholder：纯预算占位。

非 map_verified 分支强制清空地点字段：未核实却带坐标的酒店比没有坐标更危险。
这与 schemas.Hotel._promote_legacy_verified 的兼容逻辑保持同一口径。
"""
from __future__ import annotations

from typing import Optional

from ..models.schemas import Hotel, Location


def build_hotel(
    *,
    accommodation: str,
    nightly: int,
    name: str = "",
    address: str = "",
    location: Optional[Location] = None,
    poi_id: str = "",
    price_range: str = "",
    price_note: str = "",
    placeholder_name: str = "",
) -> Hotel:
    """按"有候选 / 有名字 / 没名字"三档构造 Hotel，source 只在这里赋值。

    - name:        地图核实到的名字，或模型提名的名字；空则用占位名。
    - poi_id:      高德 POI ID，非空即视为"已核实候选"分支。
    - placeholder_name: budget_placeholder 档的自定义展示名（如离线模板的
      "住宿预算（经济型）第1晚"），不传用默认占位名。
    - price_note:  不传则保留 Hotel 模型里的默认口径文案。
    """
    poi_id = (poi_id or "").strip()
    display_name = (name or "").strip()
    if poi_id:
        source = "map_verified"
    elif display_name:
        source = "model_named"
    else:
        source = "budget_placeholder"
        display_name = placeholder_name or f"住宿预算（{accommodation}）"

    verified = source == "map_verified"
    fields: dict = dict(
        name=display_name,
        # 未核实的记录不携带任何地点信息：宁可留空，也不让占位酒店看起来
        # 像一个确定的住址（_hotel_for 时代的教训）。
        address=address if verified else "",
        location=location if verified else None,
        poi_id=poi_id if verified else "",
        price_range=price_range,
        rating="",
        distance="",
        type=accommodation,
        estimated_cost=nightly,
        # 价格口径统一：房价永远按档次预留（budget_only），绝不用高德"人均消费"
        # 冒充房价——那是人均，乘人数会变双倍房费。
        price_source="estimate",
        price_policy="budget_only",
        source=source,
    )
    if price_note:
        fields["price_note"] = price_note
    return Hotel(**fields)
