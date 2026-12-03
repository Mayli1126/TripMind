"""规划查询缓存：候选池（请求画像维度）与天气摘要（城市维度，短 TTL）。

沿用 web_research_cache 的 sqlite 先例（application_database，跨重启复用）。
缓存只省"找资料"：命中后高德物化核对照常执行，事实类字段每次现核。
PLAN_CACHE_ENABLED=false 关闭（默认开）。
"""

import hashlib
import json
import os
import time

from ..infrastructure.applog import get_logger
from ..infrastructure.database import application_database

logger = get_logger(__name__)

_CANDIDATES_TTL = 24 * 3600
_WEATHER_TTL = 30 * 60


def cache_enabled() -> bool:
    return (os.getenv("PLAN_CACHE_ENABLED") or "true").strip().lower() not in {"0", "false", "off"}


def _normalize(text: str) -> str:
    """需求原文归一化：去空白与常见中英标点，措辞微调不影响命中。"""
    drop = set(" \t\r\n，。！？；：、\"'`()（）,.!?;:")
    return "".join(ch for ch in (text or "").lower() if ch not in drop)


def candidates_key(request) -> str:
    """请求画像维度 key：城市+天数+节奏+偏好+需求归一化。

    research 的输入就包括这些，key 必须忠于输入才能保证池子不偏科
    （"亲子"和"情侣"的候选池不该串味）；纯城市维度复用率高但质量有险，不做。
    """
    try:
        day_count = (int(request.end_date[8:10]) - int(request.start_date[8:10])
                     + (int(request.end_date[5:7]) - int(request.start_date[5:7])) * 30) or 1
    except (TypeError, ValueError, IndexError):
        day_count = 0
    profile = "|".join([
        (request.city or "").strip(),
        str(day_count),
        request.pace or "",
        ",".join(sorted(p or "" for p in (request.preferences or []))),
        _normalize(getattr(request, "free_text_input", "") or ""),
    ])
    return hashlib.sha256(profile.encode()).hexdigest()


def cache_get(kind: str, key: str):
    """未命中/过期/关闭返回 None；命中返回 payload 对象。"""
    if not cache_enabled():
        return None
    now = time.time()
    with application_database.connection() as db:
        db.execute("CREATE TABLE IF NOT EXISTS plan_query_cache "
                   "(kind TEXT, key TEXT, expires REAL, payload TEXT, PRIMARY KEY(kind, key))")
        row = db.execute("SELECT payload, expires FROM plan_query_cache WHERE kind=? AND key=?",
                         (kind, key)).fetchone()
    if not row or row[1] <= now:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return None


def cache_put(kind: str, key: str, payload_obj) -> None:
    if not cache_enabled():
        return
    ttl = _CANDIDATES_TTL if kind == "candidates" else _WEATHER_TTL
    payload = json.dumps(payload_obj, ensure_ascii=False)
    with application_database.connection() as db:
        db.execute("CREATE TABLE IF NOT EXISTS plan_query_cache "
                   "(kind TEXT, key TEXT, expires REAL, payload TEXT, PRIMARY KEY(kind, key))")
        db.execute("DELETE FROM plan_query_cache WHERE expires<=?", (time.time(),))
        db.execute("INSERT OR REPLACE INTO plan_query_cache VALUES(?,?,?,?)",
                   (kind, key, time.time() + ttl, payload))
