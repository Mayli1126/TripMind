"""旅行手账服务（2.4）：相册 / 便签 / 花销计算器。

定位：已拍板落地（committed/completed）的行程才可写——记录属于用户自己，
系统只提供计划骨架。事实全部来自用户输入，不做打卡推断、不调 LLM。

表：
- trip_photos   (id, trip_id, user_id, filename, created_at)
- trip_notes    (id, trip_id, user_id, content, created_at, updated_at)
- trip_expenses (id, trip_id, user_id, amount, category, note, spent_at, created_at)
"""
from __future__ import annotations

import secrets
import time
from pathlib import Path

from ..infrastructure.applog import get_logger
from ..infrastructure.database import application_database, connection
from . import trip_media_service

logger = get_logger(__name__)

EXPENSE_CATEGORIES = ("餐饮", "交通", "住宿", "购物", "门票", "娱乐", "出行", "其他")
_NOTE_MAX = 500
_AMOUNT_MAX = 10_000_000  # 单笔上限（整数元）


class TripMemoryService:
    def __init__(self, database_path: str | Path | None = None):
        self._database = database_path
        self._initialize()

    def _conn(self):
        return connection(self._database or application_database.path)

    def _initialize(self) -> None:
        with self._conn() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS trip_photos (
              id TEXT PRIMARY KEY, trip_id TEXT NOT NULL,
              user_id TEXT NOT NULL, filename TEXT NOT NULL,
              created_at INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_trip_photo ON trip_photos(trip_id, created_at);
            CREATE TABLE IF NOT EXISTS trip_notes (
              id TEXT PRIMARY KEY, trip_id TEXT NOT NULL,
              user_id TEXT NOT NULL, content TEXT NOT NULL,
              created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_trip_note ON trip_notes(trip_id, created_at);
            CREATE TABLE IF NOT EXISTS trip_expenses (
              id TEXT PRIMARY KEY, trip_id TEXT NOT NULL,
              user_id TEXT NOT NULL, amount INTEGER NOT NULL,
              category TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
              spent_at INTEGER NOT NULL, created_at INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_trip_expense ON trip_expenses(trip_id, spent_at);
            ''')

    def _assert_writable(self, trip_id: str, user_id: str) -> None:
        """所有权 + 状态门禁：跨用户一律 404（不泄露存在性），planned 不可写。"""
        with self._conn() as db:
            owner = db.execute(
                "SELECT owner_id FROM resource_owners WHERE kind='trip' AND resource_id=?",
                (trip_id,)).fetchone()
            if owner is None or owner["owner_id"] != user_id:
                raise KeyError(trip_id)
            row = db.execute("SELECT trip_status FROM trips WHERE id=?", (trip_id,)).fetchone()
            if row is None:
                raise KeyError(trip_id)
            if row["trip_status"] == "planned":
                raise ValueError("请先拍板落地这趟行程，再开始记录旅行手账")

    def _assert_readable(self, trip_id: str, user_id: str) -> None:
        with self._conn() as db:
            owner = db.execute(
                "SELECT owner_id FROM resource_owners WHERE kind='trip' AND resource_id=?",
                (trip_id,)).fetchone()
        if owner is None or owner["owner_id"] != user_id:
            raise KeyError(trip_id)

    # ---- 相册 ----

    def add_photo(self, trip_id: str, user_id: str, filename: str, data: bytes) -> dict:
        self._assert_writable(trip_id, user_id)
        with self._conn() as db:
            count = db.execute("SELECT COUNT(*) AS n FROM trip_photos WHERE trip_id=?",
                               (trip_id,)).fetchone()["n"]
        if count >= trip_media_service.MAX_PHOTOS_PER_TRIP:
            raise ValueError(f"相册最多 {trip_media_service.MAX_PHOTOS_PER_TRIP} 张照片")
        relative = trip_media_service.save_photo(user_id, trip_id, filename, data)
        photo_id = secrets.token_hex(10)
        now = int(time.time())
        with self._conn() as db:
            db.execute("INSERT INTO trip_photos VALUES (?, ?, ?, ?, ?)",
                       (photo_id, trip_id, user_id, relative, now))
        return {"id": photo_id, "created_at": now}

    def photos(self, trip_id: str, user_id: str) -> list[dict]:
        self._assert_readable(trip_id, user_id)
        with self._conn() as db:
            rows = db.execute(
                "SELECT * FROM trip_photos WHERE trip_id=? ORDER BY created_at DESC, id",
                (trip_id,)).fetchall()
        return [{"id": r["id"], "created_at": r["created_at"]} for r in rows]

    def photo_file(self, trip_id: str, user_id: str, photo_id: str) -> tuple[Path, str]:
        self._assert_readable(trip_id, user_id)
        with self._conn() as db:
            row = db.execute("SELECT filename FROM trip_photos WHERE id=? AND trip_id=?",
                             (photo_id, trip_id)).fetchone()
        if row is None:
            raise KeyError(photo_id)
        path = trip_media_service.photo_path(row["filename"])
        if not path.exists():
            raise KeyError(photo_id)
        return path, trip_media_service.media_type(row["filename"])

    def delete_photo(self, trip_id: str, user_id: str, photo_id: str) -> None:
        self._assert_writable(trip_id, user_id)
        with self._conn() as db:
            row = db.execute("SELECT filename FROM trip_photos WHERE id=? AND trip_id=?",
                             (photo_id, trip_id)).fetchone()
            if row is None:
                raise KeyError(photo_id)
            db.execute("DELETE FROM trip_photos WHERE id=?", (photo_id,))
        trip_media_service.delete_photo(row["filename"])

    # ---- 便签 ----

    def add_note(self, trip_id: str, user_id: str, content: str) -> dict:
        self._assert_writable(trip_id, user_id)
        content = (content or "").strip()
        if not content:
            raise ValueError("便签内容不能为空")
        if len(content) > _NOTE_MAX:
            raise ValueError(f"便签不超过 {_NOTE_MAX} 字")
        note_id = secrets.token_hex(10)
        now = int(time.time())
        with self._conn() as db:
            db.execute("INSERT INTO trip_notes VALUES (?, ?, ?, ?, ?, ?)",
                       (note_id, trip_id, user_id, content, now, now))
        return {"id": note_id, "content": content, "created_at": now, "updated_at": now}

    def update_note(self, trip_id: str, user_id: str, note_id: str, content: str) -> dict:
        self._assert_writable(trip_id, user_id)
        content = (content or "").strip()
        if not content:
            raise ValueError("便签内容不能为空")
        if len(content) > _NOTE_MAX:
            raise ValueError(f"便签不超过 {_NOTE_MAX} 字")
        now = int(time.time())
        with self._conn() as db:
            row = db.execute("SELECT * FROM trip_notes WHERE id=? AND trip_id=?",
                             (note_id, trip_id)).fetchone()
            if row is None:
                raise KeyError(note_id)
            db.execute("UPDATE trip_notes SET content=?, updated_at=? WHERE id=?",
                       (content, now, note_id))
        return {"id": note_id, "content": content,
                "created_at": row["created_at"], "updated_at": now}

    def delete_note(self, trip_id: str, user_id: str, note_id: str) -> None:
        self._assert_writable(trip_id, user_id)
        with self._conn() as db:
            cursor = db.execute("DELETE FROM trip_notes WHERE id=? AND trip_id=?",
                                (note_id, trip_id))
            if cursor.rowcount == 0:
                raise KeyError(note_id)

    def notes(self, trip_id: str, user_id: str) -> list[dict]:
        self._assert_readable(trip_id, user_id)
        with self._conn() as db:
            rows = db.execute(
                "SELECT * FROM trip_notes WHERE trip_id=? ORDER BY created_at DESC, id",
                (trip_id,)).fetchall()
        return [{"id": r["id"], "content": r["content"],
                 "created_at": r["created_at"], "updated_at": r["updated_at"]} for r in rows]

    # ---- 花销计算器 ----

    def add_expense(self, trip_id: str, user_id: str, *, amount: int,
                    category: str, note: str = "", spent_at: int | None = None) -> dict:
        self._assert_writable(trip_id, user_id)
        if category not in EXPENSE_CATEGORIES:
            raise ValueError(f"未知消费分类：{category}")
        if not isinstance(amount, int) or amount <= 0 or amount > _AMOUNT_MAX:
            raise ValueError("金额需为 1 以上的整数元")
        now = int(time.time())
        expense_id = secrets.token_hex(10)
        with self._conn() as db:
            db.execute("INSERT INTO trip_expenses VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (expense_id, trip_id, user_id, amount, category,
                        (note or "").strip()[:100], spent_at or now, now))
        return {"id": expense_id, "amount": amount, "category": category,
                "note": (note or "").strip()[:100], "spent_at": spent_at or now,
                "created_at": now}

    def delete_expense(self, trip_id: str, user_id: str, expense_id: str) -> None:
        self._assert_writable(trip_id, user_id)
        with self._conn() as db:
            cursor = db.execute("DELETE FROM trip_expenses WHERE id=? AND trip_id=?",
                                (expense_id, trip_id))
            if cursor.rowcount == 0:
                raise KeyError(expense_id)

    def expense_summary(self, trip_id: str, user_id: str) -> dict:
        """明细 + 分类汇总 + 合计 + 与计划预算对比（代码算，不调 LLM）。"""
        self._assert_readable(trip_id, user_id)
        import json
        with self._conn() as db:
            rows = db.execute(
                "SELECT * FROM trip_expenses WHERE trip_id=? ORDER BY spent_at DESC, created_at DESC",
                (trip_id,)).fetchall()
            plan_row = db.execute(
                "SELECT v.plan_json FROM trips t JOIN trip_versions v "
                "ON v.trip_id=t.id AND v.version=t.current_version WHERE t.id=?",
                (trip_id,)).fetchone()
        items = [{"id": r["id"], "amount": r["amount"], "category": r["category"],
                  "note": r["note"], "spent_at": r["spent_at"],
                  "created_at": r["created_at"]} for r in rows]
        by_category = {category: 0 for category in EXPENSE_CATEGORIES}
        for item in items:
            by_category[item["category"]] += item["amount"]
        total = sum(item["amount"] for item in items)
        budget_total = None
        if plan_row is not None:
            try:
                budget_total = (json.loads(plan_row["plan_json"]).get("budget") or {}).get("total")
            except (ValueError, TypeError):
                budget_total = None
        return {"items": items, "total": total, "by_category": by_category,
                "budget_total": budget_total,
                "diff": (total - budget_total) if isinstance(budget_total, int) else None}
