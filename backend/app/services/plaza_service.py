"""广场（2.5 一期）：实时引用式分享——只存分享关系，内容读行程当前版本。

设计要点（2026-12-05 与用户对齐）：
- 不复制 plan_json：详情页读时渲染行程当前版本，作者修改实时生效
- 无审核、无举报；作者可随时停止分享，删行程即失效
- 脱敏：隐藏预算为默认；对话/记忆/便签/花销明细永不公开
- 封面取手账相册最早上传的一张（时间正序），无照片返回 None 由前端兜底
"""
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path

from ..infrastructure.database import application_database, connect, connection, transaction
from . import trip_media_service

# 热度衰减：互动量 / (发布小时数 + 2)^1.5。
# SQLite 默认没编译数学函数（power/sqrt 都不可用），所以注册成 Python 函数；
# 只在这个服务的连接上注册，不改全局连接层。
HEAT_HALF_LIFE_BASE_HOURS = 2.0


def heat_score(like_count: int, fav_count: int, created_at: int, now: int) -> float:
    hours = max(0.0, (now - created_at) / 3600.0)
    return (like_count * 3 + fav_count * 5) / ((hours + HEAT_HALF_LIFE_BASE_HOURS) ** 1.5)


class PlazaService:
    def __init__(self, database_path: str | Path | None = None):
        self._database = database_path
        self._initialize()

    def _conn(self):
        # 每次连接注册一次热度函数：连接是短事务，开销可忽略；
        # 不改 infrastructure/database.py，避免给所有业务强加依赖。
        db = connect(self._database or application_database.path)
        db.create_function("plaza_heat", 4, heat_score, deterministic=True)
        return transaction(db)

    def _initialize(self) -> None:
        with self._conn() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS plaza_posts (
              id TEXT PRIMARY KEY, trip_id TEXT NOT NULL,
              owner_id TEXT NOT NULL, slug TEXT NOT NULL,
              hide_budget INTEGER NOT NULL DEFAULT 1,
              status TEXT NOT NULL DEFAULT 'visible',
              like_count INTEGER NOT NULL DEFAULT 0,
              fav_count INTEGER NOT NULL DEFAULT 0,
              copy_count INTEGER NOT NULL DEFAULT 0,
              images_json TEXT NOT NULL DEFAULT '',
              images_version INTEGER NOT NULL DEFAULT 0,
              notes_json TEXT NOT NULL DEFAULT '{}',
              created_at INTEGER NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_plaza_slug ON plaza_posts(slug);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_plaza_trip_active
              ON plaza_posts(trip_id) WHERE status='visible';
            ''')
            columns = {row["name"] for row in db.execute("PRAGMA table_info(plaza_posts)")}
            if "images_json" not in columns:
                db.execute("ALTER TABLE plaza_posts ADD COLUMN images_json TEXT NOT NULL DEFAULT ''")
            if "images_version" not in columns:
                db.execute("ALTER TABLE plaza_posts ADD COLUMN images_version INTEGER NOT NULL DEFAULT 0")
            if "notes_json" not in columns:
                db.execute("ALTER TABLE plaza_posts ADD COLUMN notes_json TEXT NOT NULL DEFAULT '{}'")
            db.executescript('''
            CREATE TABLE IF NOT EXISTS plaza_likes (
              post_id TEXT NOT NULL, user_id TEXT NOT NULL, created_at INTEGER NOT NULL,
              PRIMARY KEY (post_id, user_id));
            CREATE TABLE IF NOT EXISTS plaza_favorites (
              post_id TEXT NOT NULL, user_id TEXT NOT NULL, created_at INTEGER NOT NULL,
              PRIMARY KEY (post_id, user_id));
            CREATE TABLE IF NOT EXISTS plaza_copies (
              id TEXT PRIMARY KEY, post_id TEXT NOT NULL, user_id TEXT NOT NULL,
              new_trip_id TEXT NOT NULL, created_at INTEGER NOT NULL);
            ''')
        # 封面来自手账相册：确保 trip_photos 已建（用户还没用过手账时也要能查询）
        from .trip_memory_service import TripMemoryService
        TripMemoryService(self._database)

    def _assert_owner(self, trip_id: str, owner_id: str) -> None:
        with self._conn() as db:
            row = db.execute(
                "SELECT owner_id FROM resource_owners WHERE kind='trip' AND resource_id=?",
                (trip_id,)).fetchone()
        if row is None or row["owner_id"] != owner_id:
            raise KeyError(trip_id)

    # ---- 发布 / 停止 ----

    def create_post(self, trip_id: str, owner_id: str, hide_budget: bool = True) -> dict:
        """发布分享；同行程已分享则幂等返回原帖（不新建 slug）。"""
        self._assert_owner(trip_id, owner_id)
        with self._conn() as db:
            existing = db.execute(
                "SELECT * FROM plaza_posts WHERE trip_id=? AND status='visible'",
                (trip_id,)).fetchone()
            if existing:
                return self._post_row(existing)
            slug = secrets.token_urlsafe(6)
            post_id = secrets.token_hex(8)
            db.execute(
                "INSERT INTO plaza_posts (id, trip_id, owner_id, slug, hide_budget, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (post_id, trip_id, owner_id, slug, 1 if hide_budget else 0, int(time.time())))
            row = db.execute("SELECT * FROM plaza_posts WHERE id=?", (post_id,)).fetchone()
            trip = db.execute(
                "SELECT t.current_version, t.request_json, v.plan_json FROM trips t "
                "JOIN trip_versions v ON v.trip_id=t.id AND v.version=t.current_version "
                "WHERE t.id=?", (trip_id,)).fetchone()
        if trip is not None:
            # 发布时就把景点图解析好：封面和分享页首屏都靠它，读者打开零等待
            plan = json.loads(trip["plan_json"])
            city = json.loads(trip["request_json"] or "{}").get("city", "")
            self._attach_attraction_photos(plan, city, post_images=row,
                                           version=trip["current_version"])
            with self._conn() as db:
                row = db.execute("SELECT * FROM plaza_posts WHERE id=?", (post_id,)).fetchone()
        return self._post_row(row)

    def set_note(self, post_id: str, owner_id: str, attraction: str, text: str) -> dict:
        """分享者可给某个景点加一句自己的话（可选）；空文本即删除该句。"""
        name = (attraction or "").strip()
        if not name:
            raise ValueError("景点名不能为空")
        with self._conn() as db:
            row = db.execute("SELECT owner_id, notes_json FROM plaza_posts WHERE id=?",
                             (post_id,)).fetchone()
            if row is None:
                raise KeyError(post_id)
            if row["owner_id"] != owner_id:
                raise PermissionError(post_id)
            notes = self._notes(row["notes_json"])
            clean = (text or "").strip()[:200]
            if clean:
                notes[name] = clean
            else:
                notes.pop(name, None)
            db.execute("UPDATE plaza_posts SET notes_json=? WHERE id=?",
                       (json.dumps(notes, ensure_ascii=False), post_id))
        return notes

    @staticmethod
    def _notes(raw) -> dict:
        try:
            parsed = json.loads(raw or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _cover_from_mapping(mapping: dict, plan: dict) -> str | None:
        """封面 = 行程里第一个景点的实拍图（按当天顺序取第一张解析到图的景点）。"""
        for day in plan.get("days") or []:
            for attraction in day.get("attractions") or []:
                url = mapping.get((attraction.get("name") or "").strip())
                if url:
                    return url
        return None

    @staticmethod
    def _cover_from_images(raw_images, plan: dict) -> str | None:
        try:
            mapping = json.loads(raw_images or "{}")
        except Exception:
            return None
        return PlazaService._cover_from_mapping(mapping, plan)

    def delete_post(self, post_id: str, owner_id: str) -> None:
        with self._conn() as db:
            row = db.execute("SELECT owner_id FROM plaza_posts WHERE id=?", (post_id,)).fetchone()
            if row is None:
                raise KeyError(post_id)
            if row["owner_id"] != owner_id:
                raise PermissionError(post_id)
            db.execute("DELETE FROM plaza_posts WHERE id=?", (post_id,))

    def trip_post(self, trip_id: str, owner_id: str) -> dict | None:
        self._assert_owner(trip_id, owner_id)
        with self._conn() as db:
            row = db.execute(
                "SELECT * FROM plaza_posts WHERE trip_id=? AND status='visible'",
                (trip_id,)).fetchone()
        return self._post_row(row) if row else None

    # ---- 读取（实时渲染） ----

    def get_detail(self, slug: str, viewer_id: str | None = None) -> dict:
        """分享详情：读行程当前版本；行程被删 → KeyError（前端显示作者已删除）。"""
        with self._conn() as db:
            post = db.execute(
                "SELECT * FROM plaza_posts WHERE slug=? AND status='visible'", (slug,)).fetchone()
            if post is None:
                raise KeyError(slug)
            trip = db.execute(
                "SELECT t.id, t.title, t.request_json, t.current_version, v.plan_json "
                "FROM trips t JOIN trip_versions v ON v.trip_id=t.id AND v.version=t.current_version "
                "WHERE t.id=?", (post["trip_id"],)).fetchone()
            if trip is None:
                raise KeyError(slug)
            author = db.execute("SELECT username FROM users WHERE id=?",
                                (post["owner_id"],)).fetchone()
            cover = db.execute(
                "SELECT 1 FROM trip_photos WHERE trip_id=? LIMIT 1", (post["trip_id"],)).fetchone()
            viewer_liked = viewer_faved = False
            if viewer_id:
                viewer_liked = db.execute(
                    "SELECT 1 FROM plaza_likes WHERE post_id=? AND user_id=?",
                    (post["id"], viewer_id)).fetchone() is not None
                viewer_faved = db.execute(
                    "SELECT 1 FROM plaza_favorites WHERE post_id=? AND user_id=?",
                    (post["id"], viewer_id)).fetchone() is not None
        plan = json.loads(trip["plan_json"])
        if post["hide_budget"]:
            plan.pop("budget", None)
        request = json.loads(trip["request_json"])
        mapping = self._attach_attraction_photos(plan, request.get("city", ""),
                                                 post_images=post, version=trip["current_version"])
        return {
            "id": post["id"], "slug": post["slug"], "trip_id": post["trip_id"],
            "city": request.get("city", ""), "title": trip["title"],
            "start_date": request.get("start_date", ""), "end_date": request.get("end_date", ""),
            "days": request.get("travel_days", len(plan.get("days") or [])), "plan": plan,
            "hide_budget": bool(post["hide_budget"]),
            # 封面优先用行程第一个景点的实拍图（最能代表这趟行程），没有才回到手账照片
            "cover_url": (self._cover_from_mapping(mapping, plan)
                          or (f"/api/plaza/posts/{post['slug']}/cover" if cover else None)),
            "notes": self._notes(post["notes_json"]),
            "like_count": post["like_count"], "fav_count": post["fav_count"],
            "copy_count": post["copy_count"], "created_at": post["created_at"],
            "author": author["username"] if author else "旅行者",
            "is_owner": bool(viewer_id and viewer_id == post["owner_id"]),
            "viewer_liked": viewer_liked, "viewer_faved": viewer_faved,
            "url": f"/plaza/s/{post['slug']}", "share_url": f"/share/p/{post['slug']}",
        }

    def cover_file(self, slug: str) -> tuple[Path, str]:
        """封面 = 手账相册最早上传的一张（时间正序第一张）。"""
        with self._conn() as db:
            post = db.execute(
                "SELECT trip_id FROM plaza_posts WHERE slug=? AND status='visible'",
                (slug,)).fetchone()
            if post is None:
                raise KeyError(slug)
            photo = db.execute(
                # rowid 作次级键：同一秒内多张上传时按插入顺序取"第一张"
                "SELECT filename FROM trip_photos WHERE trip_id=? ORDER BY created_at ASC, rowid ASC LIMIT 1",
                (post["trip_id"],)).fetchone()
        if photo is None:
            raise KeyError(slug)
        path = trip_media_service.photo_path(photo["filename"])
        if not path.exists():
            raise KeyError(slug)
        return path, trip_media_service.media_type(photo["filename"])

    def _attach_attraction_photos(self, plan: dict, city: str, post_images=None,
                                  version: int = 0) -> dict:
        """给分享页景点补实拍图，并把解析结果落到 plaza_posts 里复用。

        图源按景点名解析一次就够：落库后读者每次打开都是零请求；行程改版
        （版本号变化）才重新解析。图源不可用时不影响页面，景点显示首字色块。
        """
        from .attraction_image_service import attraction_image_service

        mapping: dict[str, str] = {}
        if post_images is not None:
            try:
                mapping = json.loads(post_images["images_json"] or "{}")
            except Exception:
                mapping = {}
            if post_images["images_version"] != version:
                mapping = {}  # 行程改版：旧图可能对应旧景点，重新解析
        loaded = dict(mapping)

        missing = []
        for day in plan.get("days") or []:
            for attraction in day.get("attractions") or []:
                name = (attraction.get("name") or "").strip()
                if not name or attraction.get("image_url") or attraction.get("photos"):
                    continue
                if name in mapping:  # 已解析过（含解析不到记为空串），不再重复请求
                    continue
                missing.append((name, city))
        if missing:
            try:
                found = attraction_image_service.get_images_bulk(missing)
            except Exception:  # 图源不可用：分享页照常展示，只是没有实拍图
                found = {}
            mapping.update(found)
            for name, _ in missing:  # 解析不到也记下来，避免每次打开都重试
                mapping.setdefault(name, "")
        for day in plan.get("days") or []:
            for attraction in day.get("attractions") or []:
                if attraction.get("photos"):
                    continue
                url = mapping.get((attraction.get("name") or "").strip())
                if url:
                    attraction["photos"] = [url]
        # 有任何新解析结果就落库（部分成功也存：下次打开少等一批图源请求）
        if post_images is not None and mapping != loaded and any(mapping.values()):
            try:  # 落库复用：下次打开零图源请求
                with self._conn() as db:
                    db.execute(
                        "UPDATE plaza_posts SET images_json=?, images_version=? WHERE id=?",
                        (json.dumps(mapping, ensure_ascii=False), version, post_images["id"]))
            except Exception:
                pass
        return mapping

    def list_favorites(self, user_id: str, limit: int = 24, offset: int = 0) -> dict:
        """我的收藏：收藏的是引用，帖子停用/源行程删除后自动从收藏里消失。"""
        with self._conn() as db:
            favorites = db.execute(
                "SELECT post_id, created_at FROM plaza_favorites WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (user_id, limit + 1, offset)).fetchall()
            rows = []
            for favorite in favorites[:limit]:
                row = db.execute(
                    "SELECT p.*, t.title, t.request_json, v.plan_json, u.username, "
                    "       EXISTS(SELECT 1 FROM trip_photos ph WHERE ph.trip_id=p.trip_id) AS has_cover "
                    "FROM plaza_posts p "
                    "JOIN trips t ON t.id = p.trip_id "
                    "JOIN trip_versions v ON v.trip_id = t.id AND v.version = t.current_version "
                    "LEFT JOIN users u ON u.id = p.owner_id "
                    "WHERE p.id=? AND p.status='visible'", (favorite["post_id"],)).fetchone()
                if row is not None:
                    item = self._feed_item(row)
                    item["collected_at"] = favorite["created_at"]
                    item["faved"] = True
                    rows.append(item)
        return {"items": rows, "has_more": len(favorites) > limit,
                "next_offset": offset + len(rows)}

    def list_posts(self, sort: str = "latest", limit: int = 24, offset: int = 0) -> dict:
        """广场列表：只列可见分享，源行程已删的自动不出现（INNER JOIN）。

        排序：latest = 发布时间倒序；heat = 互动量按发布时长衰减
        （赞*3+藏*5 除以 (小时+2)^1.5）——不加衰减的话老帖会永远压住新帖。
        分页用 offset——广场体量小，深翻页风险可忽略。
        """
        if sort != "heat":
            order = "p.created_at DESC, p.id DESC"
        else:
            order = (f"plaza_heat(p.like_count, p.fav_count, p.created_at, {int(time.time())}) DESC, "
                     "p.created_at DESC, p.id DESC")
        with self._conn() as db:
            rows = db.execute(
                "SELECT p.*, t.title, t.request_json, v.plan_json, u.username, "
                "       EXISTS(SELECT 1 FROM trip_photos ph WHERE ph.trip_id=p.trip_id) AS has_cover "
                "FROM plaza_posts p "
                "JOIN trips t ON t.id = p.trip_id "
                "JOIN trip_versions v ON v.trip_id = t.id AND v.version = t.current_version "
                "LEFT JOIN users u ON u.id = p.owner_id "
                "WHERE p.status='visible' "
                f"ORDER BY {order} LIMIT ? OFFSET ?",
                (limit + 1, offset)).fetchall()
        items = [self._feed_item(row) for row in rows[:limit]]
        return {"items": items, "has_more": len(rows) > limit,
                "next_offset": offset + len(items), "sort": sort}

    def _feed_item(self, row) -> dict:
        request = json.loads(row["request_json"] or "{}")
        plan = json.loads(row["plan_json"] or "{}")
        photo_cover = self._cover_from_images(row["images_json"], plan)
        return {
            "id": row["id"], "slug": row["slug"], "trip_id": row["trip_id"],
            "title": row["title"], "city": request.get("city", ""),
            "start_date": request.get("start_date", ""), "end_date": request.get("end_date", ""),
            "days": request.get("travel_days", 0),
            "cover_url": photo_cover or (f"/api/plaza/posts/{row['slug']}/cover"
                                         if row["has_cover"] else None),
            "like_count": row["like_count"], "fav_count": row["fav_count"],
            "copy_count": row["copy_count"], "created_at": row["created_at"],
            "author": row["username"] or "旅行者",
            "url": f"/plaza/s/{row['slug']}",
            # 对外分享用带 og 标签的壳页（同源，nginx 转给后端）；站内跳转仍用 SPA 的 url。
            "share_url": f"/share/p/{row['slug']}",
        }

    # ---- 互动：点赞 / 收藏 / 复制 ----

    def _toggle(self, post_id: str, user_id: str, table: str, counter: str) -> dict:
        with self._conn() as db:
            post = db.execute("SELECT status FROM plaza_posts WHERE id=?", (post_id,)).fetchone()
            if post is None or post["status"] != "visible":
                raise KeyError(post_id)
            existing = db.execute(
                f"SELECT 1 FROM {table} WHERE post_id=? AND user_id=?", (post_id, user_id)).fetchone()
            if existing:
                db.execute(f"DELETE FROM {table} WHERE post_id=? AND user_id=?", (post_id, user_id))
                db.execute(f"UPDATE plaza_posts SET {counter}=MAX(0, {counter}-1) WHERE id=?", (post_id,))
                active = False
            else:
                db.execute(f"INSERT INTO {table}(post_id, user_id, created_at) VALUES(?, ?, ?)",
                           (post_id, user_id, int(time.time())))
                db.execute(f"UPDATE plaza_posts SET {counter}={counter}+1 WHERE id=?", (post_id,))
                active = True
            count = db.execute(
                f"SELECT {counter} AS c FROM plaza_posts WHERE id=?", (post_id,)).fetchone()["c"]
        return {"active": active, "count": count}

    def toggle_like(self, post_id: str, user_id: str) -> dict:
        return self._toggle(post_id, user_id, "plaza_likes", "like_count")

    def toggle_favorite(self, post_id: str, user_id: str) -> dict:
        return self._toggle(post_id, user_id, "plaza_favorites", "fav_count")

    def _post_row(self, row) -> dict:
        return {"id": row["id"], "trip_id": row["trip_id"], "slug": row["slug"],
                "hide_budget": bool(row["hide_budget"]), "status": row["status"],
                "created_at": row["created_at"],
                "url": f"/plaza/s/{row['slug']}",
                "share_url": f"/share/p/{row['slug']}"}


plaza_service = PlazaService()
