"""LLM 用量计量与成本估算（2.1）。

定位：每次模型调用留一条账（谁 / 干什么 / 哪个模型 / 多少 token / 多少钱 / 耗时 / 成败）。
**只有后台（管理员）可见**：不向普通用户暴露任何端点，用户侧无感知、无提示。

三条硬规则：
1. 计量绝不打断生成：写库失败只记 warning 并丢弃这一条，异常不上抛。
2. 单价未配置就记 NULL，页面显示「未配置」，**绝不猜价**。
3. 上游没给 usage 时才估算，并落 `estimated=1` 标记——不把猜测伪装成精确。
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator, Optional

from .applog import get_logger
from .database import application_database, connection

logger = get_logger(__name__)

UNKNOWN_FEATURE = "unknown"
# 归属上下文：feature 只作兜底（客户端自带 purpose 时以 purpose 为准），
# job_id / user_id 由任务执行入口绑定。
_context: ContextVar[Optional[dict]] = ContextVar("llm_usage_context", default=None)


def current_context() -> dict:
    return _context.get() or {}


@contextmanager
def bound(*, feature: Optional[str] = None, job_id: Optional[str] = None,
          user_id: Optional[str] = None) -> Iterator[None]:
    """在当前上下文上叠加归属信息，退出时还原（线程/异步安全）。"""
    merged = dict(current_context())
    for key, value in (("feature", feature), ("job_id", job_id), ("user_id", user_id)):
        if value:
            merged[key] = value
    token = _context.set(merged)
    try:
        yield
    finally:
        _context.reset(token)


def set_context(*, feature: Optional[str] = None, job_id: Optional[str] = None,
                user_id: Optional[str] = None):
    """无 with 语法的装配入口（任务执行器在整个生命周期内绑定），返回还原令牌。"""
    merged = dict(current_context())
    for key, value in (("feature", feature), ("job_id", job_id), ("user_id", user_id)):
        if value:
            merged[key] = value
    return _context.set(merged)


def reset_context(token) -> None:
    _context.reset(token)


# ---------------------------------------------------------------------------
# 计价：元 / 百万 token；未配置模型返回 None
# ---------------------------------------------------------------------------
_price_cache: dict[str, tuple[str, dict[str, dict[str, Decimal]]]] = {}
_price_lock = threading.Lock()


def _raw_prices_json() -> str:
    try:
        from ..config import get_settings
        return (get_settings().llm_price_json or "").strip()
    except Exception:  # 配置层异常不能让计量瘫掉
        return (os.getenv("LLM_PRICE_JSON") or "").strip()


def _price_table() -> dict[str, dict[str, Decimal]]:
    raw = _raw_prices_json()
    with _price_lock:
        cached = _price_cache.get("table")
        if cached and cached[0] == raw:
            return cached[1]
        table: dict[str, dict[str, Decimal]] = {}
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("LLM_PRICE_JSON 不是合法 JSON，按「未配置价格」处理")
                parsed = {}
            if isinstance(parsed, dict):
                for model, value in parsed.items():
                    if not isinstance(value, dict):
                        continue
                    try:
                        table[str(model)] = {
                            "in": Decimal(str(value.get("in", 0))),
                            "out": Decimal(str(value.get("out", 0))),
                        }
                    except (InvalidOperation, TypeError, ValueError):
                        logger.warning(f"LLM_PRICE_JSON 中 {model} 的单价格式不合法，已跳过")
        _price_cache["table"] = (raw, table)
        return table


def price_for(model: str) -> Optional[dict[str, Decimal]]:
    table = _price_table()
    return table.get(model) or table.get("default")


def pricing_configured() -> bool:
    return bool(_price_table())


def pricing_view() -> dict:
    """给管理端展示的单价视图；未配置就明说，不用 0 假装是免费。"""
    table = _price_table()
    return {
        "configured": bool(table),
        "currency": "CNY",
        "unit": "元/百万 token",
        "models": {
            name: {"input_yuan_per_million": float(price["in"]),
                   "output_yuan_per_million": float(price["out"])}
            for name, price in table.items()
        },
        "hint": "" if table else "未配置单价：花费显示为「未配置」，预算闸门不生效（配置 LLM_PRICE_JSON 后生效）",
    }


def cost_micros(model: str, prompt_tokens: int, completion_tokens: int) -> Optional[int]:
    """微元（1 元 = 1e6 微元）整数；单价未配置返回 None。

    单价单位是「元/百万 token」，因此 1 token 的微元数正好等于单价本身，
    整数运算不引入浮点误差（小数单价用 Decimal 四舍五入）。
    """
    price = price_for(model)
    if not price:
        return None
    total = Decimal(prompt_tokens) * price["in"] + Decimal(completion_tokens) * price["out"]
    return int(total.quantize(Decimal("1"), rounding="ROUND_HALF_UP"))


def _yuan(micros: Optional[int]) -> Optional[float]:
    return None if micros is None else round(micros / 1_000_000, 4)


# ---------------------------------------------------------------------------
# 字符估算：上游未返回 usage 时的兜底（明确标记 estimated）
# ---------------------------------------------------------------------------
def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(round(cjk / 1.5 + other / 4)))


def estimate_prompt_tokens(messages: Any) -> int:
    if not isinstance(messages, list):
        return 0
    chars = 0
    for message in messages:
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                chars += len(content)
            elif isinstance(content, list):
                # 多模态内容按文本部分估算，图片 token 无法可靠估算，宁可少算也不虚报。
                chars += sum(len(part.get("text", "")) for part in content if isinstance(part, dict))
            chars += len(str(message.get("role", "")))
        else:
            chars += len(str(message))
    # 角色标记与分隔符的固定开销
    return estimate_tokens("x" * chars) + 4 * len(messages)


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT, job_id TEXT,
  feature TEXT NOT NULL,
  model TEXT NOT NULL,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0,
  estimated INTEGER NOT NULL DEFAULT 0,
  stream INTEGER NOT NULL DEFAULT 0,
  ok INTEGER NOT NULL DEFAULT 1,
  error_type TEXT,
  latency_ms INTEGER NOT NULL DEFAULT 0,
  cost_micros INTEGER,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at);
CREATE INDEX IF NOT EXISTS idx_llm_usage_job ON llm_usage(job_id);
CREATE INDEX IF NOT EXISTS idx_llm_usage_feature ON llm_usage(feature, created_at);
CREATE INDEX IF NOT EXISTS idx_llm_usage_user ON llm_usage(user_id, created_at);
"""


class LLMUsageStore:
    def __init__(self, database_path: str | Path | None = None):
        self._database = database_path
        self._ready_path: Optional[str] = None
        self._lock = threading.Lock()

    def _target_path(self) -> Path:
        return Path(self._database or application_database.path)

    def _conn(self):
        return connection(self._target_path())

    def initialize(self) -> None:
        # 记录"已在哪个库建过表"：测试会切换 application_database.path，
        # 只用一个布尔标记会把新库当成已初始化，随后 insert 直接报 no such table。
        target = str(self._target_path())
        if self._ready_path == target:
            return
        with self._lock:
            if self._ready_path == target:
                return
            with self._conn() as db:
                db.executescript(_SCHEMA)
            self._ready_path = target

    def add(self, row: dict) -> None:
        self.initialize()
        for attempt in range(3):
            try:
                with self._conn() as db:
                    db.execute(
                        """INSERT INTO llm_usage(user_id, job_id, feature, model, prompt_tokens,
                             completion_tokens, total_tokens, cached_tokens, estimated, stream,
                             ok, error_type, latency_ms, cost_micros, created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (row.get("user_id"), row.get("job_id"), row["feature"], row["model"],
                         row["prompt_tokens"], row["completion_tokens"], row["total_tokens"],
                         row["cached_tokens"], row["estimated"], row["stream"], row["ok"],
                         row.get("error_type"), row["latency_ms"], row["cost_micros"],
                         row["created_at"]),
                    )
                return
            except Exception as exc:  # 计量不能影响生成
                if "locked" in str(exc).lower() and attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                logger.warning(f"LLM 用量写入失败（已丢弃本条）：{type(exc).__name__} {exc}")
                return

    # -- 聚合 -------------------------------------------------------------
    def summary(self, days: int = 7) -> dict:
        self.initialize()
        days = max(1, min(int(days), 90))
        since = int(time.time()) - days * 86400
        today_start = _day_start(int(time.time()))
        with self._conn() as db:
            daily = [dict(r) for r in db.execute(
                """SELECT date(created_at,'unixepoch','localtime') AS day,
                          COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS total_tokens,
                          COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,
                          COALESCE(SUM(completion_tokens),0) AS completion_tokens,
                          SUM(cost_micros) AS cost_micros,
                          SUM(CASE WHEN cost_micros IS NULL THEN 1 ELSE 0 END) AS unpriced_calls,
                          SUM(estimated) AS estimated_calls
                     FROM llm_usage WHERE created_at >= ?
                    GROUP BY day ORDER BY day""", (since,))]
            by_feature = [dict(r) for r in db.execute(
                """SELECT feature, COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS total_tokens,
                          SUM(cost_micros) AS cost_micros,
                          SUM(CASE WHEN cost_micros IS NULL THEN 1 ELSE 0 END) AS unpriced_calls
                     FROM llm_usage WHERE created_at >= ?
                    GROUP BY feature ORDER BY calls DESC""", (since,))]
            by_model = [dict(r) for r in db.execute(
                """SELECT model, COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS total_tokens,
                          SUM(cost_micros) AS cost_micros,
                          SUM(CASE WHEN cost_micros IS NULL THEN 1 ELSE 0 END) AS unpriced_calls
                     FROM llm_usage WHERE created_at >= ?
                    GROUP BY model ORDER BY calls DESC""", (since,))]
            totals = db.execute(
                """SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS total_tokens,
                          SUM(cost_micros) AS cost_micros,
                          SUM(CASE WHEN cost_micros IS NULL THEN 1 ELSE 0 END) AS unpriced_calls,
                          SUM(estimated) AS estimated_calls,
                          COUNT(DISTINCT job_id) AS jobs
                     FROM llm_usage WHERE created_at >= ?""", (since,)).fetchone()
            today = db.execute(
                """SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS total_tokens,
                          SUM(cost_micros) AS cost_micros,
                          SUM(CASE WHEN cost_micros IS NULL THEN 1 ELSE 0 END) AS unpriced_calls
                     FROM llm_usage WHERE created_at >= ?""", (today_start,)).fetchone()
        return {
            "days": days,
            "today": _decorate(today),
            "range": _decorate(totals),
            "daily": [_decorate(r) for r in daily],
            "by_feature": [_decorate(r) for r in by_feature],
            "by_model": [_decorate(r) for r in by_model],
        }

    def recent(self, limit: int = 50) -> list[dict]:
        self.initialize()
        limit = max(1, min(int(limit), 200))
        with self._conn() as db:
            rows = db.execute(
                """SELECT id, user_id, job_id, feature, model, prompt_tokens, completion_tokens,
                          total_tokens, cached_tokens, estimated, stream, ok, error_type,
                          latency_ms, cost_micros, created_at
                     FROM llm_usage ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
        return [dict(r, cost_yuan=_yuan(r["cost_micros"])) for r in rows]

    def spent_today_micros(self, user_id: Optional[str] = None) -> int:
        """今日已花（微元）。有未计价调用时只汇总已知部分，另由 unpriced 计数暴露。"""
        self.initialize()
        since = _day_start(int(time.time()))
        sql = "SELECT COALESCE(SUM(cost_micros),0) AS spent FROM llm_usage WHERE created_at >= ?"
        params: list[Any] = [since]
        if user_id:
            sql += " AND user_id = ?"
            params.append(user_id)
        with self._conn() as db:
            return int(db.execute(sql, params).fetchone()["spent"] or 0)


def _day_start(now: int) -> int:
    """本地时区当日 0 点的时间戳（与 date(...,'localtime') 口径一致）。"""
    local = time.localtime(now)
    return int(time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1)))


def _decorate(row: Any) -> dict:
    data = dict(row)
    micros = data.pop("cost_micros", None)
    data["cost_yuan"] = _yuan(micros)
    data["cost_known"] = micros is not None
    return data


# ---------------------------------------------------------------------------
# 记录入口（LLMClient 调用）
# ---------------------------------------------------------------------------
_default_store: Optional[LLMUsageStore] = None
_store_lock = threading.Lock()


def store() -> LLMUsageStore:
    global _default_store
    if _default_store is None:
        with _store_lock:
            if _default_store is None:
                _default_store = LLMUsageStore()
    return _default_store


def record(*, model: str, purpose: Optional[str], prompt_tokens: int = 0,
           completion_tokens: int = 0, cached_tokens: int = 0, estimated: bool = False,
           latency_ms: int = 0, ok: bool = True, error_type: Optional[str] = None,
           stream: bool = False) -> None:
    """一次调用一行账。任何异常都被吞掉——账目不能影响生成。

    `LLM_METER_ENABLED=false` 是总开关（测试用：避免把假调用写进开发库）；
    生产默认开启。
    """
    if os.getenv("LLM_METER_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return
    try:
        ctx = current_context()
        feature = purpose or ctx.get("feature") or UNKNOWN_FEATURE
        prompt_tokens = max(0, int(prompt_tokens or 0))
        completion_tokens = max(0, int(completion_tokens or 0))
        store().add({
            "user_id": ctx.get("user_id"), "job_id": ctx.get("job_id"),
            "feature": feature, "model": model or UNKNOWN_FEATURE,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "cached_tokens": max(0, int(cached_tokens or 0)),
            "estimated": 1 if estimated else 0, "stream": 1 if stream else 0,
            "ok": 1 if ok else 0, "error_type": (error_type or None),
            "latency_ms": max(0, int(latency_ms or 0)),
            "cost_micros": cost_micros(model, prompt_tokens, completion_tokens),
            "created_at": int(time.time()),
        })
    except Exception as exc:
        logger.warning(f"LLM 计量失败（已跳过）：{type(exc).__name__} {exc}")


# ---------------------------------------------------------------------------
# 预算闸门（默认关：不配额度就不生效）
# ---------------------------------------------------------------------------
def budget_status(user_id: Optional[str] = None) -> dict:
    from ..config import get_settings
    settings = get_settings()
    daily = float(settings.llm_daily_budget_yuan or 0)
    per_user = float(settings.llm_daily_budget_yuan_per_user or 0)
    enabled = (daily > 0 or per_user > 0) and pricing_configured()
    spent = store().spent_today_micros() if daily > 0 else 0
    user_spent = store().spent_today_micros(user_id) if (per_user > 0 and user_id) else 0
    return {
        "enabled": enabled,
        "configured": daily > 0 or per_user > 0,
        "daily_yuan": daily or None,
        "per_user_yuan": per_user or None,
        "today_spent_yuan": _yuan(spent),
        "today_user_spent_yuan": _yuan(user_spent),
        "pricing_configured": pricing_configured(),
    }


def enforce_budget(user_id: str) -> None:
    """提交新任务前检查；超额度明确告知（429），不静默限流。"""
    state = budget_status(user_id)
    if not state["enabled"]:
        return
    from fastapi import HTTPException

    daily, per_user = state["daily_yuan"], state["per_user_yuan"]
    if daily and (state["today_spent_yuan"] or 0) >= daily:
        raise HTTPException(status_code=429, detail="今日模型额度已用完，明日 0 点恢复；已提交的任务不受影响")
    if per_user and (state["today_user_spent_yuan"] or 0) >= per_user:
        raise HTTPException(status_code=429, detail="你今日的模型额度已用完，明日 0 点恢复；已提交的任务不受影响")
