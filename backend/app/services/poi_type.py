"""高德 POI 类别判定：这个地点能不能当游玩目的地。

为什么需要这一层——高德文本检索的第一条经常不是景点：

- "苏堤" 首条是 `190301 地名地址信息;交通地名;道路名`，第三条才是
  `110200 风景名胜` 且带父景区（西湖）。取首条既拿到一个"路名"当景点，
  又把父子关系丢掉了，于是"西湖 + 苏堤"能同时进行程。
- "苏州园林项目部" 首条是 `170200 公司企业;公司`，而它的 city_name
  就是"杭州市"。同城校验对这类脏数据完全无效，只有类别码能挡。

类别码可能是复合值（`110202|061000`），按 `|` 拆开逐个判定，任一可游玩即放行。

判定顺序：白名单（含细分段）→ 其余一律拦 → 仅在类别码缺失时退回业态文字。
之所以改成"默认拦"，是不拦的代价被实测证实过：村委会（`130106` 政府机构）、
投资公司（`160000` 金融保险）、新时代文明实践站（`140000` 泛化科教文化场所）
都被当成景点排进了行程——它们既不是路名也不是公司企业代号，只靠黑名单补不完。
而 33 个真实景点（跨 6 个城市）全部落在 11 段与 1401/0805/19xx/0610 细分段里，
白名单没有误杀任何一个。
"""

from __future__ import annotations

from typing import Any

# 就是游玩目的地：风景名胜（含公园、寺庙、古镇）。
# 只有这一段能整段放行——它的子类几乎都是景点。
PLAYABLE_PREFIXES = ("11",)

# 其余都得看细分码，因为泛化码会把社区设施放进来：
# 1401 博物馆（"浙江博物馆"140100）
# 1404 美术馆（"浙江美术馆"140400）
# 1406 科技馆（"浙江省科技馆"140600）
# 0805 休闲场所/游乐场（"上海迪士尼乐园"080501 放行，但"体育休闲服务场所"080000 拦）
# 1901/1902 自然地名（山、河、湖——"京杭大运河杭州段"是 190204）
# 1907 热点地名（"河坊街"的合格条目落在这一段）
# 0610 特色商业街/步行街（宽窄巷子、春熙路、回民街、田子坊）
# 不放：1405 图书馆、080603 剧场——不是行程景点。
# 若发现合法类别被误杀，在这里补细分码，不要退回到"整段放行"。
PLAYABLE_SEGMENTS = ("1401", "1404", "1406", "0805", "1901", "1902", "1907", "0610")

# 类别码对、实际却是管理或服务设施的名称特征。
# 高德把"杭州西湖风景名胜区管理委员会"归进 110200 风景名胜，而 110200 同时
# 也是"九溪烟树""西湖风景区-苏堤"这类真景点的码，无法按细分码区分，只能看名称。
SERVICE_NAME_WORDS = (
    "管理委员会", "管委会", "管理局", "管理处", "管理中心",
    "游客服务中心", "售票处", "售票点", "停车场", "派出所",
    "卫生室", "卫生服务站", "文创店", "便利店", "小卖部",
)

# 餐饮类别码：用户明确要美食时放行，否则"桐乡乌镇咬强羊"会被当成景点排进行程。
FOOD_PREFIX = "05"

# 类别码缺失时的文字兜底。先判拦截词，再判放行词——"XX酒店中餐厅"这种
# 名称像酒店、业态其实是餐饮的记录，必须以业态为准。
BLOCKED_WORDS = (
    "公司", "企业", "办事处", "厂", "停车场", "公交", "地铁", "车站", "机场",
    "住宅", "小区", "公寓", "学校", "大学", "医院", "银行", "餐厅", "饭店",
    "酒店", "宾馆", "民宿", "商场", "超市", "购物中心",
)
PLAYABLE_WORDS = (
    "风景", "景点", "公园", "博物馆", "纪念馆", "美术馆", "展览", "寺", "庙",
    "道观", "教堂", "步行街", "商业街", "古镇", "乐园", "湿地", "园林", "遗址",
    "长城", "故居", "塔", "湖", "山",
)


def _codes(type_code: str) -> list[str]:
    """拆开复合类别码：高德用 `|` 表示一条记录的多个类别。"""
    return [part.strip() for part in str(type_code or "").split("|") if part.strip()]


def is_playable_type(type_code: str, type_text: str = "", *, allow_food: bool = False) -> bool:
    """按高德类别码判定是否为可游玩目的地；码缺失时退回业态文字。"""
    codes = _codes(type_code)
    if codes:
        if allow_food and any(code[:2] == FOOD_PREFIX for code in codes):
            return True
        if any(code[:2] in PLAYABLE_PREFIXES for code in codes):
            return True
        return any(code[:4] in PLAYABLE_SEGMENTS for code in codes)
    text = str(type_text or "")
    if text:
        if any(word in text for word in BLOCKED_WORDS):
            return False
        if any(word in text for word in PLAYABLE_WORDS):
            return True
        # 有业态文字但没有信号（如"其他"），不凭此拦。
        return True
    # 完全没有类别信息：多为测试替身或上游缺字段。保持放行，与历史行为一致，
    # 真实的高德结果一定带 typecode，不会走到这里。
    return True


def is_playable_poi(poi: Any, *, allow_food: bool = False) -> bool:
    """同时接受 POIInfo（type）与 PlaceHit（category 存业态文字）。"""
    if poi is None:
        return False
    name = str(getattr(poi, "name", "") or "")
    # 名称否决要先于类别判定：管委会的类别码就是"风景名胜"。
    if any(word in name for word in SERVICE_NAME_WORDS):
        return False
    type_text = getattr(poi, "type", "") or getattr(poi, "category", "")
    return is_playable_type(getattr(poi, "type_code", ""), type_text, allow_food=allow_food)
