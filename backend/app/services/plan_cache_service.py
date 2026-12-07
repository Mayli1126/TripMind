"""规划查询缓存：候选池（请求画像维度）与天气摘要（城市维度，短 TTL）。

沿用 web_research_cache 的 sqlite 先例（application_database，跨重启复用）。
缓存只省"找资料"：命中后高德物化核对照常执行，事实类字段每次现核。
PLAN_CACHE_ENABLED=false 关闭（默认开）。
"""

import hashlib
import json
import os
import random
import threading
import time
from collections import Counter

from ..infrastructure.applog import get_logger
from ..infrastructure.database import application_database

logger = get_logger(__name__)

_CANDIDATES_TTL = 24 * 3600
_WEATHER_TTL = 30 * 60

# 空结果只记短 TTL：查不到的地点不该被永久判死，也不该每次重打上游。
_NEGATIVE_TTL = 60
# TTL 抖动比例：同批写入的 key 不落在同一秒过期，避免整批一起失效。
_TTL_JITTER = 0.1

_inflight_lock = threading.Lock()
_inflight: dict[tuple[str, str], threading.Event] = {}
_stats_lock = threading.Lock()
_stats: Counter = Counter()

# 建表一次化：此前 CREATE TABLE 内联在 cache_get/cache_put 每次调用里，把读变成写事务、抢写锁。
# 改为"按库路径懒建一次"：_schema_done 记录已建过的库路径，同路径后续不再发 DDL。
# 双检锁保证并发首访只建一次；DDL 抛错不置位、下次重试（不把失败缓存成"已初始化"）。
_schema_lock = threading.Lock()
_schema_done: "str | None" = None


def reset_schema_guard_for_tests() -> None:
    """仅测试用：清掉"已建表"标记，使下一次调用重新走 _ensure_schema。"""
    global _schema_done
    with _schema_lock:
        _schema_done = None


def _ensure_schema(db) -> None:
    """在当前连接 db 上确保 plan_query_cache 存在（按库路径每进程一次）。

    IF NOT EXISTS 幂等；成功才把 _schema_done 置为该库路径。库路径变化（如测试换临时库）
    自然触发重建一次。DDL 失败原样上抛、不置位。调用方持有并传入自己的连接 db。
    """
    global _schema_done
    target = str(application_database.path)
    if _schema_done == target:
        return
    with _schema_lock:
        if _schema_done == target:
            return
        db.execute("CREATE TABLE IF NOT EXISTS plan_query_cache "
                   "(kind TEXT, key TEXT, expires REAL, payload TEXT, PRIMARY KEY(kind, key))")
        _schema_done = target


def cache_stats() -> dict:
    """按 kind 汇总命中/未命中/空结果/合并等待次数，供线上与压测观察。"""
    with _stats_lock:
        snapshot = dict(_stats)
    summary: dict[str, dict[str, int]] = {}
    for (kind, outcome), value in snapshot.items():
        summary.setdefault(kind, {})[outcome] = value
    return summary


def reset_cache_stats() -> None:
    with _stats_lock:
        _stats.clear()


def _count(kind: str, outcome: str) -> None:
    with _stats_lock:
        _stats[(kind, outcome)] += 1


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
        _ensure_schema(db)
        row = db.execute("SELECT payload, expires FROM plan_query_cache WHERE kind=? AND key=?",
                         (kind, key)).fetchone()
    if not row or row[1] <= now:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return None


def cache_put(kind: str, key: str, payload_obj, *, ttl: float | None = None) -> None:
    if not cache_enabled():
        return
    if ttl is None:
        ttl = _CANDIDATES_TTL if kind == "candidates" else _WEATHER_TTL
    # 抖动：同一批写入的 key 不在同一秒过期，避免整批同时失效后再一起回源。
    ttl *= random.uniform(1 - _TTL_JITTER, 1 + _TTL_JITTER)
    payload = json.dumps(payload_obj, ensure_ascii=False)
    with application_database.connection() as db:
        _ensure_schema(db)
        db.execute("DELETE FROM plan_query_cache WHERE expires<=?", (time.time(),))
        db.execute("INSERT OR REPLACE INTO plan_query_cache VALUES(?,?,?,?)",
                   (kind, key, time.time() + ttl, payload))


def _negative_kind(kind: str) -> str:
    return f"{kind}:negative"


def cache_get_or_load(kind: str, key: str, loader, *,
                      negative_ttl: float = _NEGATIVE_TTL,
                      wait_seconds: float = 30.0):
    """读缓存，未命中时按 key 合并重建；loader 返回 None 记短期 negative。

    三件事一起解决：
    - **击穿**：同一 key 并发重建时只放一个线程跑 loader，其余等它写完缓存，
      醒来直接命中；100 并发因此只打一次上游。
    - **穿透**：loader 明确没有结果时记 60 秒 negative，不反复查不存在的地点。
    - **雪崩**：写入时的 TTL 抖动（见 cache_put）打散过期时间。

    缓存关闭时退化为直连——没有缓存可写，合并也没有意义。
    """
    if not cache_enabled():
        return loader()

    cached = cache_get(kind, key)
    if cached is not None:
        _count(kind, "hit")
        return cached
    if cache_get(_negative_kind(kind), key) is not None:
        _count(kind, "negative")
        return None

    token = (kind, key)
    deadline = time.monotonic() + wait_seconds
    while True:
        with _inflight_lock:
            event = _inflight.get(token)
            leader = event is None
            if leader:
                event = threading.Event()
                _inflight[token] = event
        if leader:
            # 抢到领导权后再确认一次：上一个重建者可能刚写完缓存并退出，
            # 不复查就会重复跑一次 loader（100 并发实测会变成 2 次）。
            cached = cache_get(kind, key)
            if cached is None and cache_get(_negative_kind(kind), key) is None:
                break
            with _inflight_lock:
                _inflight.pop(token, None)
            event.set()
            if cached is not None:
                _count(kind, "hit")
                return cached
            _count(kind, "negative")
            return None
        _count(kind, "waited")
        if not event.wait(timeout=max(0.0, deadline - time.monotonic())):
            # 领头线程卡住（库被锁、上游极慢）时自己接手，不无限干等。
            if time.monotonic() >= deadline:
                return loader()
            continue
        cached = cache_get(kind, key)
        if cached is not None:
            _count(kind, "hit_after_wait")
            return cached
        if cache_get(_negative_kind(kind), key) is not None:
            _count(kind, "negative")
            return None
        # 领头线程失败且没留下任何结果：自己再抢一次领导权。
        if time.monotonic() >= deadline:
            return loader()

    try:
        _count(kind, "miss")
        payload = loader()
        if payload is None:
            _count(kind, "loader_empty")
            cache_put(_negative_kind(kind), key, {"empty": True}, ttl=negative_ttl)
            return None
        cache_put(kind, key, payload)
        return payload
    finally:
        with _inflight_lock:
            _inflight.pop(token, None)
        event.set()
