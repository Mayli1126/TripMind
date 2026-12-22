"""行程问答只读工具：高德天气/地点/路线，以及 web_research（联网模型薄包装）。

适配 SimpleAgent 的 MCPToolAdapter 鸭子类型（expanded_tools / call_expanded），
供行程问答 Agent 挂载。纪律：

- 所有工具均为只读（read_only=True），SimpleAgent 的只读白名单直接接纳；
- 地点与路线工具直接复用 amap_service，和规划阶段共用同一套数据与缓存；
- web_research 是带联网能力模型的薄包装：检索、交叉、汇总在模型内部完成，
  本层只做结构化解析、来源校验、缓存与每日限额；
- 来源 URL 只落工具结果（诊断层）；用户文案不粘贴 URL，工具成功时可说明
  数据来源与截至日期；
- facts 定位为参考信息层，永不直接改变硬排程；
- 查不到就明确失败，绝不编造。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from ..infrastructure.database import application_database
from ..infrastructure.task_trace import emit
from urllib.parse import urlsplit


def safe_source_url(value: str) -> bool:
    """只保存网页地址；应用不主动抓取结果 URL，避免执行网页中的内容。"""
    try:
        parsed = urlsplit(value)
        return parsed.scheme in {"https", "http"} and bool(parsed.hostname) and not parsed.username
    except ValueError:
        return False


class ToolUnavailable(RuntimeError):
    """工具不可用或预算耗尽；SimpleAgent 会收到 ok=false，不得据此编造。"""


def _flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def assistant_tools_enabled() -> bool:
    """挂载总开关：需要确认线上对话模型支持 function calling 后再打开。"""
    return _flag("ASSISTANT_TOOLS_ENABLED")


# ---------------------------------------------------------------------------
# SimpleAgent 适配器（鸭子类型兼容 MCPToolAdapter）
# ---------------------------------------------------------------------------

class LocalToolAdapter:
    """本地函数工具适配器：ToolProvider 契约的 REST/模型实现。

    kind 标注传输类型（rest=高德 REST 接口，model=联网模型薄包装），
    只用于诊断展示，不改变执行路径。
    """

    def __init__(self, name: str, description: str,
                 tools: list[dict[str, Any]], executor: Callable[[str, dict], str],
                 kind: str = "rest") -> None:
        self.name = name
        self.kind = kind
        self.description = description
        self.expandable = True
        self._tools = tools
        self._executor = executor

    def expanded_tools(self) -> list[dict[str, Any]]:
        return self._tools

    def call_expanded(self, expanded_name: str, arguments: dict[str, Any]) -> str:
        return self._executor(expanded_name, arguments)


# ---------------------------------------------------------------------------
# weather_query：高德天气，数据源与规划阶段共用（含 amap_service 自身缓存）
# ---------------------------------------------------------------------------

_WEATHER_SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string", "description": "城市名，如：武汉"}},
    "required": ["city"],
    "additionalProperties": False,
}


def _weather_query(city: str) -> str:
    from .amap_service import get_amap_service
    forecast = get_amap_service().get_weather(city)
    payload = {"ok": True, "city": city, "as_of": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
               "forecast": [item.model_dump(mode="json") for item in forecast]}
    return json.dumps(payload, ensure_ascii=False)


def _execute_weather(_name: str, arguments: dict[str, Any]) -> str:
    city = str(arguments.get("city") or "").strip()
    if not city:
        return json.dumps({"ok": False, "error": "缺少 city 参数"}, ensure_ascii=False)
    return _weather_query(city)


# ---------------------------------------------------------------------------
# 地点/路线：复用 amap_service 的只读方法，不新增数据通道
# ---------------------------------------------------------------------------

_POI_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "keywords": {"type": "string", "description": "地点关键词，如景点名、餐厅类型"},
        "city": {"type": "string", "description": "城市名"},
    },
    "required": ["keywords", "city"],
    "additionalProperties": False,
}

_POI_DETAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "poi_id": {"type": "string", "description": "高德 POI id，必须来自 poi_search 结果或计划快照"},
    },
    "required": ["poi_id"],
    "additionalProperties": False,
}

_AROUND_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "near": {"type": "string", "description": "中心地点名称或地址"},
        "city": {"type": "string", "description": "城市名"},
        "keywords": {"type": "string", "description": "想找什么，如美食、咖啡、景点；默认美食"},
        "radius": {"type": "integer", "minimum": 100, "maximum": 50000,
                   "description": "搜索半径（米），默认 2000"},
    },
    "required": ["near", "city"],
    "additionalProperties": False,
}

_ROUTE_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "origin": {"type": "string", "description": "起点名称或地址"},
        "destination": {"type": "string", "description": "终点名称或地址"},
        "city": {"type": "string", "description": "所在城市；公交路线需要"},
        "mode": {"type": "string", "enum": ["walking", "driving", "transit"],
                 "description": "交通方式，默认 walking"},
    },
    "required": ["origin", "destination"],
    "additionalProperties": False,
}


def _poi_payload(poi: Any) -> dict[str, Any]:
    location = getattr(poi, "location", None)
    return {
        "id": poi.id,
        "name": poi.name,
        "type": poi.type,
        "type_code": poi.type_code,
        "address": poi.address,
        "city": poi.city_name,
        "tel": poi.tel,
        "location": ({"longitude": location.longitude, "latitude": location.latitude}
                     if location is not None else None),
        "amap_average_cost": poi.amap_average_cost,
    }


def _execute_poi_search(_name: str, arguments: dict[str, Any]) -> str:
    keywords = str(arguments.get("keywords") or "").strip()
    city = str(arguments.get("city") or "").strip()
    if not keywords or not city:
        raise ToolUnavailable("poi_search 需要 keywords 和 city")
    from .amap_service import get_amap_service
    pois = get_amap_service().search_poi(keywords, city)
    if not pois:
        raise ToolUnavailable("没有找到相关地点，请换一个更具体的名称")
    return json.dumps({"ok": True, "source": "amap", "city": city, "keywords": keywords,
                       "pois": [_poi_payload(poi) for poi in pois[:6]]}, ensure_ascii=False)


def _execute_poi_detail(_name: str, arguments: dict[str, Any]) -> str:
    poi_id = str(arguments.get("poi_id") or "").strip()
    if not poi_id:
        raise ToolUnavailable("poi_detail 需要 poi_id")
    from .amap_service import get_amap_service
    detail = get_amap_service().get_poi_detail(poi_id)
    if not detail:
        raise ToolUnavailable("未找到该地点详情；请先用 poi_search 获取有效 id")
    return json.dumps({"ok": True, "source": "amap", "poi_id": poi_id, "detail": detail},
                      ensure_ascii=False, default=str)


def _execute_around_search(_name: str, arguments: dict[str, Any]) -> str:
    near = str(arguments.get("near") or "").strip()
    city = str(arguments.get("city") or "").strip()
    keywords = str(arguments.get("keywords") or "美食").strip() or "美食"
    radius = int(arguments.get("radius") or 2000)
    if not near or not city:
        raise ToolUnavailable("around_search 需要 near 和 city")
    from .amap_service import get_amap_service
    service = get_amap_service()
    location = service.geocode(near, city)
    if location is None:
        matches = service.search_poi(near, city)
        location = matches[0].location if matches else None
    if location is None:
        raise ToolUnavailable("无法定位附近参考地点，请换一个更明确的中心地点")
    pois = service.search_restaurants(keywords, city, location, radius)
    if not pois:
        raise ToolUnavailable("附近没有搜到相关地点")
    return json.dumps({
        "ok": True, "source": "amap", "near": near, "city": city, "keywords": keywords,
        "radius": radius,
        "center": {"longitude": location.longitude, "latitude": location.latitude},
        "pois": [_poi_payload(poi) for poi in pois[:8]],
    }, ensure_ascii=False)


def _execute_route_plan(_name: str, arguments: dict[str, Any]) -> str:
    origin = str(arguments.get("origin") or "").strip()
    destination = str(arguments.get("destination") or "").strip()
    mode = str(arguments.get("mode") or "walking").strip()
    city = str(arguments.get("city") or "").strip() or None
    if not origin or not destination:
        raise ToolUnavailable("route_plan 需要 origin 和 destination")
    if mode not in ("walking", "driving", "transit"):
        raise ToolUnavailable("mode 只能是 walking、driving 或 transit")
    if mode == "transit" and not city:
        raise ToolUnavailable("公交路线查询需要 city")
    from .amap_service import get_amap_service
    info = get_amap_service().plan_route(
        origin, destination, origin_city=city, destination_city=city, route_type=mode)
    seconds = int(float(info.get("duration") or 0))
    return json.dumps({
        "ok": True, "source": "amap", "origin": origin, "destination": destination,
        "city": city, "mode": mode, "distance_m": info.get("distance", 0),
        "duration_seconds": seconds, "duration_minutes": round(seconds / 60),
        "description": info.get("description", ""),
    }, ensure_ascii=False)


def _execute_places(name: str, arguments: dict[str, Any]) -> str:
    if name == "poi_search":
        return _execute_poi_search(name, arguments)
    if name == "poi_detail":
        return _execute_poi_detail(name, arguments)
    if name == "around_search":
        return _execute_around_search(name, arguments)
    raise ToolUnavailable(f"未知地点工具：{name}")


# ---------------------------------------------------------------------------
# web_research：联网模型薄包装 + 结构化契约解析
# ---------------------------------------------------------------------------

_WEBSEARCH_SYSTEM = (
    "你是联网研究助手，通过真实网页检索回答旅行相关问题。只输出一个 JSON 对象，结构："
    '{"facts":[{"type":"opening_hours|reservation|price|other","value":"事实内容",'
    '"source_url":"https://...","as_of":"YYYY-MM-DD"}],"suggestions":["游览建议"]}'
    "。每个事实必须来自真实检索结果并附来源网址；查不到就 facts 返回空数组，"
    "不得编造、不得把推测写成事实。suggestions 最多 5 条。不输出代码围栏与说明文字。"
)

_WEB_RESEARCH_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "要研究的问题，尽量具体"}},
    "required": ["query"],
    "additionalProperties": False,
}


def _websearch_llm():
    from ..infrastructure.llm_client import LLMClient
    model = (os.getenv("LLM_WEBSEARCH_MODEL") or "").strip()
    if not model:
        raise ToolUnavailable("未配置联网研究模型（LLM_WEBSEARCH_MODEL）")
    client = LLMClient(model=model, temperature=0.2, max_tokens=2400, purpose="assistant")
    extra: dict[str, Any] = {}
    raw_extra = (os.getenv("LLM_WEBSEARCH_EXTRA") or "").strip()
    if raw_extra:
        try:
            extra = json.loads(raw_extra)
        except ValueError:
            extra = {}
    return client, extra


def _parse_research(raw: str) -> dict[str, Any]:
    """结构化优先，非法 JSON 降级为纯文本参考（不进 advisory）。"""
    try:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            raise ValueError("未找到 JSON")
        data = json.loads(match.group(0))
        if not isinstance(data, dict):
            raise ValueError("非对象")
    except ValueError:
        return {"mode": "text", "summary": raw[:2000], "facts": [], "suggestions": []}
    facts: list[dict[str, Any]] = []
    for item in data.get("facts") or []:
        if not isinstance(item, dict):
            continue
        value = str(item.get("value") or "").strip()
        if not value:
            continue
        source = str(item.get("source_url") or "").strip()
        # 来源只落诊断层；无效来源不丢弃事实，但标记为未溯源。
        facts.append({"type": str(item.get("type") or "other")[:20], "value": value[:300],
                      "source_url": source if safe_source_url(source) else "",
                      "as_of": str(item.get("as_of") or "")[:10],
                      "sourced": bool(safe_source_url(source))})
    suggestions = [str(item).strip()[:200] for item in (data.get("suggestions") or []) if str(item).strip()][:5]
    return {"mode": "structured", "facts": facts, "suggestions": suggestions}


# ---- 联网研究建表一次化（P1-2）----
# web_research_cache / web_research_budget 此前内联 CREATE TABLE，每次联网调用抢写锁。
# 改为按"表名+库身份"进程级 once：首访建一次，IF NOT EXISTS 幂等，DDL 失败不置位、下次重试。
_schema_guard_lock = threading.Lock()
_schema_guard_done: set = set()


def _schema_target() -> str:
    """数据库身份字符串，作为 once 键的一部分。

    生产 application_database 是带 .path 的单例，永远走字符串键；测试假库(_TempDatabase)
    无 .path 但有 ._path，退而用它。id() 兜底只在"既无 .path 也无 ._path、且非
    ApplicationDatabase 的测试假对象"时才命中。_schema_guard_done 会随不同库路径增长——
    生产只有一个路径、测试用临时库，规模可忽略；需重置调 reset_web_research_schema_for_tests()，
    不做额外淘汰逻辑。
    """
    return str(getattr(application_database, "path", None)
               or getattr(application_database, "_path", None)
               or f"obj-{id(application_database)}")


def _ensure_schema(db, table: str, ddl: str) -> None:
    """在当前连接 db 上确保 table 存在（每库每表进程内一次）。

    双检锁；db.execute 抛错原样上抛、不置位，下次调用重试。见 _schema_target 的键说明。
    """
    key = f"{table}@{_schema_target()}"
    if key in _schema_guard_done:
        return
    with _schema_guard_lock:
        if key in _schema_guard_done:
            return
        db.execute(ddl)
        _schema_guard_done.add(key)


def reset_web_research_schema_for_tests() -> None:
    """仅测试用：清空 once 标记，使下一调用重新建表。"""
    with _schema_guard_lock:
        _schema_guard_done.clear()


def _web_research_budget(db, day: str, limit: int) -> int:
    _ensure_schema(db, "web_research_budget",
                   "CREATE TABLE IF NOT EXISTS web_research_budget (day TEXT PRIMARY KEY, used INTEGER NOT NULL, last_at REAL NOT NULL)")
    row = db.execute("SELECT used FROM web_research_budget WHERE day=?", (day,)).fetchone()
    used = int(row[0]) if row else 0
    if used >= limit:
        raise ToolUnavailable("今日联网研究次数已用完，请明天再试")
    db.execute("INSERT INTO web_research_budget(day,used,last_at) VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET used=excluded.used,last_at=excluded.last_at",
               (day, used + 1, time.time()))
    return used


def _web_research(query: str) -> str:
    query = query.strip()[:2000]
    if not query:
        raise ToolUnavailable("研究问题为空")
    day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    limit = int(os.getenv("WEB_RESEARCH_DAILY_LIMIT") or 60)
    cache_hours = float(os.getenv("WEB_RESEARCH_CACHE_HOURS") or 24)
    key = hashlib.sha256(query.encode()).hexdigest()
    with application_database.connection() as db:
        _ensure_schema(db, "web_research_cache",
                       "CREATE TABLE IF NOT EXISTS web_research_cache (key TEXT PRIMARY KEY, expires REAL NOT NULL, payload TEXT NOT NULL)")
        cached = db.execute("SELECT payload FROM web_research_cache WHERE key=? AND expires>?",
                            (key, time.time())).fetchone()
        if cached:
            emit("web_research", "invoke", "completed", hit=True)
            return cached[0]
    client, extra = _websearch_llm()
    started = time.perf_counter()
    try:
        with application_database.connection() as db:
            _web_research_budget(db, day, limit)
        raw = client.invoke(
            [{"role": "system", "content": _WEBSEARCH_SYSTEM},
             {"role": "user", "content": query + "。今天是 " + day + "，注意信息时效。"}],
            **({"extra_body": extra} if extra else {}),
        )
    except ToolUnavailable:
        raise
    except Exception as exc:
        emit("web_research", "invoke", "failed", duration_ms=int((time.perf_counter() - started) * 1000),
             error_type=type(exc).__name__)
        raise ToolUnavailable("联网研究未能返回可靠结果，不能据此声称已核验") from None
    result = {"ok": True, "query": query, "as_of": day, **_parse_research(raw)}
    payload = json.dumps(result, ensure_ascii=False)
    with application_database.connection() as db:
        db.execute("DELETE FROM web_research_cache WHERE expires<=?", (time.time(),))
        db.execute("INSERT OR REPLACE INTO web_research_cache VALUES(?,?,?)",
                   (key, time.time() + cache_hours * 3600, payload))
    emit("web_research", "invoke", "completed", hit=False,
         duration_ms=int((time.perf_counter() - started) * 1000))
    return payload


def _execute_web_research(_name: str, arguments: dict[str, Any]) -> str:
    return _web_research(str(arguments.get("query") or ""))


# ---------------------------------------------------------------------------
# 注册入口：按配置决定哪些工具存在；离线/未配置时注册表为空，行为退化为纯对话
# ---------------------------------------------------------------------------

def assistant_tool_adapters() -> list[LocalToolAdapter]:
    adapters: list[LocalToolAdapter] = []
    from ..config import get_settings
    settings = get_settings()
    if bool(getattr(settings, "amap_api_key", "").strip()):
        adapters.append(LocalToolAdapter(
            name="tripmind_weather",
            description="TripMind 高德天气查询",
            tools=[{"name": "weather_query", "description": "查询中国城市实时与未来几天天气预报",
                    "schema": _WEATHER_SCHEMA, "read_only": True}],
            executor=_execute_weather,
        ))
        adapters.append(LocalToolAdapter(
            name="tripmind_places",
            description="TripMind 高德地点查询",
            tools=[
                {"name": "poi_search",
                 "description": "按关键词搜索城市内的景点、餐厅等地点，返回 id、名称、类型、地址、坐标、电话",
                 "schema": _POI_SEARCH_SCHEMA, "read_only": True},
                {"name": "poi_detail",
                 "description": "按高德 POI id 查询地点详情（地址、电话、营业信息等，返回中有什么就用什么）",
                 "schema": _POI_DETAIL_SCHEMA, "read_only": True},
                {"name": "around_search",
                 "description": "以某个地点为中心搜索附近地点（美食、咖啡等），返回 id、名称、类型、地址、坐标",
                 "schema": _AROUND_SEARCH_SCHEMA, "read_only": True},
            ],
            executor=_execute_places,
        ))
        adapters.append(LocalToolAdapter(
            name="tripmind_route",
            description="TripMind 高德路线查询",
            tools=[{"name": "route_plan",
                    "description": "查询两点之间的步行/驾车/公交路线，返回距离与预计耗时",
                    "schema": _ROUTE_PLAN_SCHEMA, "read_only": True}],
            executor=_execute_route_plan,
        ))
    if (os.getenv("LLM_WEBSEARCH_MODEL") or "").strip():
        adapters.append(LocalToolAdapter(
            name="tripmind_research",
            description="TripMind 联网研究",
            tools=[{"name": "web_research", "description": "联网检索开放时间、预约政策、票价等时效信息，返回带来源的事实与建议",
                    "schema": _WEB_RESEARCH_SCHEMA, "read_only": True}],
            executor=_execute_web_research,
            kind="model",
        ))
    return adapters
