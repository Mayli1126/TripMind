"""管理员看板指标（2.3b）：只读聚合，来源全部是已落库的业务表与既有快照。

边界：
- 只做计数与按日聚合，不新增埋点表、不写任何数据；
- 表不存在（全新库）时该项按 0 返回，不让看板 500；
- 计数按本地时区自然日，与 LLM 账单（llm_meter）口径一致；
- 不做 Prometheus/OTel（2.2 已裁决不做），进程级指标仍只在诊断快照里。
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

from ..infrastructure.database import application_database

# 漏斗：从注册到分享的五个已落库节点，顺序即用户路径。
FUNNEL_STEPS = (
    ("users", "注册用户"),
    ("jobs", "提交规划任务"),
    ("trips", "产出行程"),
    ("revised", "发生过修订"),
    ("shared", "分享到广场"),
)


def _tables(db) -> set[str]:
    return {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _scalar(db, sql: str, params: tuple = ()) -> int:
    return int(db.execute(sql, params).fetchone()[0] or 0)


def _count(db, tables: set[str], table: str, sql: str, params: tuple = ()) -> int:
    return _scalar(db, sql, params) if table in tables else 0


def _daily(db, tables: set[str], table: str, sql: str, params: tuple = ()) -> dict[str, int]:
    if table not in tables:
        return {}
    return {row["day"]: int(row["value"] or 0) for row in db.execute(sql, params)}


def _day_start(now: int) -> int:
    local = time.localtime(now)
    return int(time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1)))


def _iso_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def summary() -> dict:
    """看板顶部指标卡 + 漏斗 + 健康灯条。"""
    from .operations_service import queue_snapshot
    from ..infrastructure.tool_provider import tool_health

    now = int(time.time())
    today = _day_start(now)
    today_iso = _iso_utc(today)
    with application_database.connection() as db:
        tables = _tables(db)
        users = _count(db, tables, "users", "SELECT COUNT(*) FROM users")
        jobs = _count(db, tables, "resource_owners",
                      "SELECT COUNT(*) FROM resource_owners WHERE kind='job'")
        trips = _count(db, tables, "trips", "SELECT COUNT(*) FROM trips")
        revised = _count(db, tables, "trips", "SELECT COUNT(*) FROM trips WHERE current_version > 1")
        shared = _count(db, tables, "plaza_posts",
                        "SELECT COUNT(*) FROM plaza_posts WHERE status='visible'")
        cards = {
            "users": {"total": users, "today": _count(
                db, tables, "users", "SELECT COUNT(*) FROM users WHERE created_at >= ?", (today,))},
            "jobs": {"total": jobs, "today": _count(
                db, tables, "resource_owners",
                "SELECT COUNT(*) FROM resource_owners WHERE kind='job' AND created_at >= ?", (today,))},
            "trips": {"total": trips, "today": _count(
                db, tables, "trips", "SELECT COUNT(*) FROM trips WHERE created_at >= ?", (today_iso,))},
            "guides": {"total": _count(db, tables, "guide_sources", "SELECT COUNT(*) FROM guide_sources"),
                       "today": _count(db, tables, "guide_sources",
                                       "SELECT COUNT(*) FROM guide_sources WHERE created_at >= ?", (today_iso,))},
            "plaza": {"total": shared, "today": _count(
                db, tables, "plaza_posts",
                "SELECT COUNT(*) FROM plaza_posts WHERE status='visible' AND created_at >= ?", (today,))},
        }
        extra = {
            "guides_parsed": _count(db, tables, "guide_sources",
                                    "SELECT COUNT(*) FROM guide_sources WHERE parse_status='parsed'"),
            "plaza_likes": _count(db, tables, "plaza_likes", "SELECT COUNT(*) FROM plaza_likes"),
            "plaza_favorites": _count(db, tables, "plaza_favorites", "SELECT COUNT(*) FROM plaza_favorites"),
            "revision_versions": _count(db, tables, "trip_versions",
                                        "SELECT COUNT(*) FROM trip_versions WHERE version > 1"),
        }
    totals = {"users": users, "jobs": jobs, "trips": trips, "revised": revised, "shared": shared}
    funnel = [{"key": key, "label": label, "value": totals[key]} for key, label in FUNNEL_STEPS]
    for index, step in enumerate(funnel):
        # 转化率相对上一步；第一步没有上游，记为 None。
        step["rate"] = None if index == 0 or not funnel[index - 1]["value"] else round(
            step["value"] / funnel[index - 1]["value"], 4)

    queues = queue_snapshot()
    health = tool_health.snapshot()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cards": cards,
        "extra": extra,
        "funnel": funnel,
        "health": {
            "queue_available": bool(queues.get("available")),
            "queue_scope": queues.get("scope"),
            "dead_letters": queues.get("dead_letters"),
            "dead_letter_alert": bool(queues.get("dead_letter_alert")),
            "oldest_queue_wait_seconds": queues.get("oldest_sampled_queue_wait_seconds"),
            "unhealthy_tools": health.get("unhealthy", []),
            "tracked_tools": health.get("tracked", 0),
        },
    }


def timeseries(days: int = 7) -> dict:
    """最近 N 天的按日趋势：业务计数 + LLM 调用与花费（花费口径同 /admin/llm/usage）。"""
    from ..infrastructure import llm_meter

    days = max(1, min(int(days), 90))
    now = int(time.time())
    today = _day_start(now)
    since = today - (days - 1) * 86400
    since_iso = _iso_utc(since)
    with application_database.connection() as db:
        tables = _tables(db)
        users = _daily(db, tables, "users",
                       "SELECT date(created_at,'unixepoch','localtime') AS day, COUNT(*) AS value "
                       "FROM users WHERE created_at >= ? GROUP BY day", (since,))
        jobs = _daily(db, tables, "resource_owners",
                      "SELECT date(created_at,'unixepoch','localtime') AS day, COUNT(*) AS value "
                      "FROM resource_owners WHERE kind='job' AND created_at >= ? GROUP BY day", (since,))
        trips = _daily(db, tables, "trips",
                       "SELECT date(created_at,'localtime') AS day, COUNT(*) AS value "
                       "FROM trips WHERE created_at >= ? GROUP BY day", (since_iso,))
        revisions = _daily(db, tables, "trip_versions",
                           "SELECT date(created_at,'localtime') AS day, COUNT(*) AS value "
                           "FROM trip_versions WHERE version > 1 AND created_at >= ? GROUP BY day", (since_iso,))
    llm_daily = {row["day"]: row for row in llm_meter.store().summary(days=days)["daily"]}

    series = []
    for offset in range(days - 1, -1, -1):
        day = datetime.fromtimestamp(today - offset * 86400).strftime("%Y-%m-%d")
        usage = llm_daily.get(day, {})
        series.append({
            "day": day,
            "users": users.get(day, 0),
            "jobs": jobs.get(day, 0),
            "trips": trips.get(day, 0),
            "revisions": revisions.get(day, 0),
            "llm_calls": int(usage.get("calls") or 0),
            "llm_tokens": int(usage.get("total_tokens") or 0),
            "llm_cost_yuan": usage.get("cost_yuan"),
            "llm_cost_known": bool(usage.get("cost_known")),
        })
    return {"days": days, "series": series}
