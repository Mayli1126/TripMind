"""行程列表封面：取「第一个带图的景点」，解析一次后按版本缓存复用。

规划生成的景点本身不带图（图片是展示层补的），所以列表封面需要在读取时
补齐。做法与分享页同源：按景点名去图源取图，结果落库（trip_cover_cache），
同一行程同一版本只解析一次；解析不到也记一笔，避免每次刷新都白等。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..infrastructure.database import application_database, connection

_TTL_SECONDS = 30 * 24 * 3600


class TripCoverService:
    def __init__(self, database_path: str | Path | None = None):
        self._database = database_path
        self._initialize()

    def _conn(self):
        return connection(self._database or application_database.path)

    def _initialize(self) -> None:
        with self._conn() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS trip_cover_cache ("
                "trip_id TEXT PRIMARY KEY, version INTEGER NOT NULL, "
                "url TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL)")

    def _cached(self, trip_id: str, version: int) -> tuple[bool, str]:
        """返回 (是否已解析过, 图片地址)；已解析但无图为 ("", True)。"""
        with self._conn() as db:
            row = db.execute("SELECT version, url, created_at FROM trip_cover_cache WHERE trip_id=?",
                             (trip_id,)).fetchone()
        if row is None or row["version"] != version:
            return False, ""
        if time.time() - row["created_at"] > _TTL_SECONDS:
            return False, ""
        return True, row["url"]

    def _store(self, trip_id: str, version: int, url: str) -> None:
        with self._conn() as db:
            db.execute(
                "INSERT INTO trip_cover_cache (trip_id, version, url, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(trip_id) DO UPDATE SET version=excluded.version, "
                "url=excluded.url, created_at=excluded.created_at",
                (trip_id, version, url or "", int(time.time())))

    def _first_attraction(self, trip_id: str, version: int, city: str) -> str | None:
        with self._conn() as db:
            row = db.execute("SELECT plan_json FROM trip_versions WHERE trip_id=? AND version=?",
                             (trip_id, version)).fetchone()
        if row is None:
            return None
        try:
            plan = json.loads(row["plan_json"])
        except Exception:
            return None
        for day in plan.get("days") or []:
            for attraction in day.get("attractions") or []:
                if attraction.get("image_url") or attraction.get("photos"):
                    return None  # 行程里自带图，_summary 已取到，无需解析
                name = (attraction.get("name") or "").strip()
                if name:
                    return name
        return None

    def attach(self, summaries: list, deadline_seconds: float = 2.0) -> list:
        """给缺封面的行程补图（就地修改并返回同一列表）。"""
        from .attraction_image_service import attraction_image_service

        pending = []
        for summary in summaries:
            if getattr(summary, "cover_image_url", None):
                continue
            resolved, url = self._cached(summary.id, summary.current_version)
            if resolved:
                if url:
                    summary.cover_image_url = url
                continue
            name = self._first_attraction(summary.id, summary.current_version, summary.city)
            if not name:
                self._store(summary.id, summary.current_version, "")
                continue
            pending.append((summary, name))
        if not pending:
            return summaries

        try:
            found = attraction_image_service.get_images_bulk(
                [(name, summary.city) for summary, name in pending],
                deadline_seconds=deadline_seconds)
        except Exception:  # 图源不可用：列表照常展示，只是用城市色块兜底
            return summaries
        for summary, name in pending:
            url = found.get(name, "")
            summary.cover_image_url = url or None
            # 只有拿到图才写缓存；没拿到不写，留给下次重试
            if url:
                self._store(summary.id, summary.current_version, url)
        return summaries


trip_cover_service = TripCoverService()
