"""广场 2.5 一期测试：实时渲染/脱敏/封面/幂等/停用与删除兜底。"""
import io
import os
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest import mock

from PIL import Image

from app.models.schemas import SavedTripCreate
from app.services.auth_service import auth_service
from app.services.plaza_service import PlazaService
from app.services.trip_memory_service import TripMemoryService
from app.services.trip_store_service import TripStoreService
from tests.test_revision_graph import _plan, _request


def _png(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


class PlazaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "plaza.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.memory = TripMemoryService(self.db)
        self.plaza = PlazaService(self.db)
        trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                      owner_id="owner-1")
        self.trip_id = trip.id
        self.trips.commit_trip(self.trip_id)

    def test_share_detail_strips_budget_by_default(self):
        post = self.plaza.create_post(self.trip_id, "owner-1")
        detail = self.plaza.get_detail(post["slug"], viewer_id="owner-1")
        self.assertNotIn("budget", detail["plan"], "默认应隐藏预算")
        self.assertTrue(detail["is_owner"])
        self.assertEqual(detail["city"], _plan().city)

    def test_hide_budget_false_keeps_budget(self):
        post = self.plaza.create_post(self.trip_id, "owner-1", hide_budget=False)
        detail = self.plaza.get_detail(post["slug"])
        self.assertIn("budget", detail["plan"])

    def test_detail_follows_current_version_live(self):
        post = self.plaza.create_post(self.trip_id, "owner-1")
        revised = deepcopy(_plan())
        revised.overall_suggestions = "改版后的建议"
        from app.models.schemas import SavedTripUpdate
        self.trips.add_version(self.trip_id, SavedTripUpdate(plan=revised, change_note="改一版"))
        detail = self.plaza.get_detail(post["slug"])
        self.assertEqual(detail["plan"]["overall_suggestions"], "改版后的建议", "详情应实时跟随")

    def test_cover_uses_earliest_photo(self):
        self.memory.add_photo(self.trip_id, "owner-1", "a.png", _png((10, 20, 30)))
        self.memory.add_photo(self.trip_id, "owner-1", "b.png", _png((200, 100, 50)))
        post = self.plaza.create_post(self.trip_id, "owner-1")
        path, _ = self.plaza.cover_file(post["slug"])
        self.assertEqual(path.read_bytes(), _png((10, 20, 30)), "封面应为最早上传的一张")

    def test_no_photo_cover_is_none(self):
        post = self.plaza.create_post(self.trip_id, "owner-1")
        detail = self.plaza.get_detail(post["slug"])
        self.assertIsNone(detail["cover_url"])
        with self.assertRaises(KeyError):
            self.plaza.cover_file(post["slug"])

    def test_duplicate_share_is_idempotent(self):
        first = self.plaza.create_post(self.trip_id, "owner-1")
        again = self.plaza.create_post(self.trip_id, "owner-1")
        self.assertEqual(first["slug"], again["slug"], "重复分享应返回原帖")

    def test_stop_share_makes_link_dead(self):
        post = self.plaza.create_post(self.trip_id, "owner-1")
        self.plaza.delete_post(post["id"], "owner-1")
        with self.assertRaises(KeyError):
            self.plaza.get_detail(post["slug"])

    def test_deleted_trip_link_degrades(self):
        post = self.plaza.create_post(self.trip_id, "owner-1")
        self.trips.delete_trip(self.trip_id)
        with self.assertRaises(KeyError):
            self.plaza.get_detail(post["slug"])

    def test_cross_user_cannot_share_or_stop(self):
        with self.assertRaises(KeyError):
            self.plaza.create_post(self.trip_id, "intruder")
        post = self.plaza.create_post(self.trip_id, "owner-1")
        with self.assertRaises(PermissionError):
            self.plaza.delete_post(post["id"], "intruder")


class PlazaAuthGateTests(unittest.TestCase):
    """广场分享页免登录可看，但发布/停止必须登录（中间件级验证）。"""

    def _client(self):
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        from app.api.auth import AuthMiddleware

        app = FastAPI()
        app.add_middleware(AuthMiddleware)

        @app.get("/api/plaza/posts/{slug}")
        def read_post(slug: str, request: Request):
            return {"slug": slug, "viewer": getattr(request.state, "user", None)}

        @app.get("/api/plaza/posts")
        def list_posts(request: Request):
            return {"items": [], "viewer": getattr(request.state, "user", None)}

        @app.post("/api/plaza/posts")
        def write_post():
            return {"ok": True}

        @app.delete("/api/plaza/posts/{post_id}")
        def stop_share(post_id: str):
            return {"ok": True}

        return TestClient(app)

    def test_anonymous_can_view_share_page(self):
        with self._client() as client, \
             mock.patch("app.api.auth.auth_service.session_user", return_value=None):
            response = client.get("/api/plaza/posts/demo-slug")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["viewer"], "匿名访问不带用户身份")

    def test_logged_in_viewer_identity_passed_through(self):
        user = {"id": "u1", "role": "user"}
        with self._client() as client, \
             mock.patch("app.api.auth.auth_service.session_user", return_value=user):
            response = client.get("/api/plaza/posts/demo-slug")
        self.assertEqual(response.json()["viewer"]["id"], "u1")

    def test_anonymous_can_browse_feed(self):
        with self._client() as client, \
             mock.patch("app.api.auth.auth_service.session_user", return_value=None):
            response = client.get("/api/plaza/posts")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["viewer"])

    def test_write_endpoints_require_login(self):
        with self._client() as client, \
             mock.patch("app.api.auth.auth_service.session_user", return_value=None):
            self.assertEqual(client.post("/api/plaza/posts").status_code, 401)
            self.assertEqual(client.delete("/api/plaza/posts/p1").status_code, 401)


class PlazaFeedTests(unittest.TestCase):
    """广场列表：只列可见、源行程已删自动消失、分页与排序。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "feed.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.plaza = PlazaService(self.db)
        self.trip_ids = []
        for _ in range(3):
            trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                          owner_id="owner-1")
            self.trips.commit_trip(trip.id)
            self.trip_ids.append(trip.id)

    def test_feed_lists_visible_posts_only(self):
        first = self.plaza.create_post(self.trip_ids[0], "owner-1")
        self.plaza.create_post(self.trip_ids[1], "owner-1")
        self.plaza.delete_post(first["id"], "owner-1")
        feed = self.plaza.list_posts()
        self.assertEqual(len(feed["items"]), 1, "停止分享的帖子不应出现在列表")

    def test_feed_hides_posts_of_deleted_trip(self):
        self.plaza.create_post(self.trip_ids[0], "owner-1")
        self.trips.delete_trip(self.trip_ids[0])
        feed = self.plaza.list_posts()
        self.assertEqual(feed["items"], [], "源行程被删的分享自动不再列出")

    def test_feed_pagination(self):
        for trip_id in self.trip_ids:
            self.plaza.create_post(trip_id, "owner-1")
        page = self.plaza.list_posts(limit=2)
        self.assertEqual(len(page["items"]), 2)
        self.assertTrue(page["has_more"])
        rest = self.plaza.list_posts(limit=2, offset=page["next_offset"])
        self.assertEqual(len(rest["items"]), 1)
        self.assertFalse(rest["has_more"])
        ids = {item["id"] for item in page["items"]} | {item["id"] for item in rest["items"]}
        self.assertEqual(len(ids), 3, "分页不应重复或漏帖")

    def test_feed_item_carries_card_fields(self):
        self.plaza.create_post(self.trip_ids[0], "owner-1", hide_budget=True)
        item = self.plaza.list_posts()["items"][0]
        for field in ("slug", "title", "city", "days", "author", "url", "created_at"):
            self.assertIn(field, item)
        self.assertEqual(item["city"], _plan().city)
        self.assertTrue(item["url"].startswith("/plaza/s/"))


class PlazaAttractionPhotoTests(unittest.TestCase):
    """分享页景点实拍图：有结果就挂到 photos，图源不可用不影响页面。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "photo.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.plaza = PlazaService(self.db)
        trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                      owner_id="owner-1")
        self.trip_id = trip.id
        self.trips.commit_trip(self.trip_id)
        self.post = self.plaza.create_post(self.trip_id, "owner-1")

    def test_photos_attached_when_source_returns_url(self):
        from app.services.attraction_image_service import attraction_image_service
        with mock.patch.dict(os.environ, {"ATTRACTION_IMAGE_ENABLED": "true"}), \
             mock.patch.object(type(attraction_image_service), "get_images_bulk",
                               return_value={"故宫博物院": "https://example.com/gugong.jpg"}):
            detail = self.plaza.get_detail(self.post["slug"])
        names = {a["name"]: a for day in detail["plan"]["days"] for a in day["attractions"]}
        self.assertEqual(names["故宫博物院"]["photos"], ["https://example.com/gugong.jpg"])
        self.assertEqual(names.get("景山公园", {}).get("photos"), [], "取不到图的景点保持空列表")

    def test_detail_survives_image_source_failure(self):
        from app.services.attraction_image_service import attraction_image_service
        with mock.patch.dict(os.environ, {"ATTRACTION_IMAGE_ENABLED": "true"}), \
             mock.patch.object(type(attraction_image_service), "get_images_bulk",
                               side_effect=RuntimeError("图源挂了")):
            detail = self.plaza.get_detail(self.post["slug"])
        self.assertEqual(detail["city"], _request().city, "图源故障不应影响详情返回")

    def test_resolved_images_are_reused_without_second_lookup(self):
        """图源解析一次即落库：第二次打开分享页不再请求图源（零延迟）。"""
        from app.services.attraction_image_service import attraction_image_service
        with mock.patch.dict(os.environ, {"ATTRACTION_IMAGE_ENABLED": "true"}), \
             mock.patch.object(type(attraction_image_service), "get_images_bulk",
                               return_value={"故宫博物院": "https://example.com/gugong.jpg"}) as bulk:
            self.plaza.get_detail(self.post["slug"])
            self.assertEqual(bulk.call_count, 1)
            detail = self.plaza.get_detail(self.post["slug"])
            self.assertEqual(bulk.call_count, 1, "第二次打开不应再请求图源")
        names = {a["name"]: a for day in detail["plan"]["days"] for a in day["attractions"]}
        self.assertEqual(names["故宫博物院"]["photos"], ["https://example.com/gugong.jpg"])

    def test_images_re_resolved_after_trip_revision(self):
        """行程改版后版本号变化 → 图片重新解析（旧图可能对应已删景点）。"""
        from app.models.schemas import SavedTripUpdate
        from app.services.attraction_image_service import attraction_image_service
        with mock.patch.dict(os.environ, {"ATTRACTION_IMAGE_ENABLED": "true"}), \
             mock.patch.object(type(attraction_image_service), "get_images_bulk",
                               return_value={"故宫博物院": "https://example.com/a.jpg"}):
            self.plaza.get_detail(self.post["slug"])
        revised = deepcopy(_plan())
        revised.overall_suggestions = "改版"
        self.trips.add_version(self.trip_id, SavedTripUpdate(plan=revised, change_note="改一版"))
        with mock.patch.dict(os.environ, {"ATTRACTION_IMAGE_ENABLED": "true"}), \
             mock.patch.object(type(attraction_image_service), "get_images_bulk",
                               return_value={"故宫博物院": "https://example.com/b.jpg"}) as bulk:
            detail = self.plaza.get_detail(self.post["slug"])
            self.assertEqual(bulk.call_count, 1, "改版后应重新解析")
        names = {a["name"]: a for day in detail["plan"]["days"] for a in day["attractions"]}
        self.assertEqual(names["故宫博物院"]["photos"], ["https://example.com/b.jpg"])


class PlazaCoverAndNotesTests(unittest.TestCase):
    """封面取行程第一个景点的实拍图；分享者可给景点加一句自己的话。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "cover.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.memory = TripMemoryService(self.db)
        self.plaza = PlazaService(self.db)
        trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                      owner_id="owner-1")
        self.trip_id = trip.id
        self.trips.commit_trip(self.trip_id)

    def _publish(self, images: dict | None = None):
        from app.services.attraction_image_service import attraction_image_service
        with mock.patch.dict(os.environ, {"ATTRACTION_IMAGE_ENABLED": "true"}), \
             mock.patch.object(type(attraction_image_service), "get_images_bulk",
                               return_value=images or {}):
            return self.plaza.create_post(self.trip_id, "owner-1")

    def test_cover_is_first_attraction_photo(self):
        post = self._publish({"故宫博物院": "https://example.com/a.jpg",
                              "景山公园": "https://example.com/b.jpg"})
        detail = self.plaza.get_detail(post["slug"])
        self.assertEqual(detail["cover_url"], "https://example.com/a.jpg",
                         "封面应取行程第一个景点（故宫）的实拍图")

    def test_cover_falls_back_to_journal_photo(self):
        post = self._publish()  # 图源无结果
        self.memory.add_photo(self.trip_id, "owner-1", "j.png", _png((30, 60, 90)))
        detail = self.plaza.get_detail(post["slug"])
        self.assertEqual(detail["cover_url"], f"/api/plaza/posts/{post['slug']}/cover")

    def test_feed_cover_matches_first_attraction(self):
        self._publish({"故宫博物院": "https://example.com/a.jpg"})
        item = self.plaza.list_posts()["items"][0]
        self.assertEqual(item["cover_url"], "https://example.com/a.jpg")

    def test_owner_can_add_and_remove_attraction_note(self):
        post = self._publish()
        notes = self.plaza.set_note(post["id"], "owner-1", "故宫博物院", "周一去人最少")
        self.assertEqual(notes["故宫博物院"], "周一去人最少")
        detail = self.plaza.get_detail(post["slug"])
        self.assertEqual(detail["notes"]["故宫博物院"], "周一去人最少")
        self.plaza.set_note(post["id"], "owner-1", "故宫博物院", "  ")
        self.assertNotIn("故宫博物院", self.plaza.get_detail(post["slug"])["notes"])

    def test_only_owner_can_write_note(self):
        post = self._publish()
        with self.assertRaises(PermissionError):
            self.plaza.set_note(post["id"], "intruder", "故宫博物院", "我来说两句")

    def test_note_requires_attraction_name(self):
        post = self._publish()
        with self.assertRaises(ValueError):
            self.plaza.set_note(post["id"], "owner-1", "  ", "没有名字")


class PlazaInteractionTests(unittest.TestCase):
    """互动：点赞/收藏可切换且计数一致；复制生成自己的行程并解耦。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "inter.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.plaza = PlazaService(self.db)
        trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                      owner_id="owner-1")
        self.trip_id = trip.id
        self.trips.commit_trip(self.trip_id)
        self.post = self.plaza.create_post(self.trip_id, "owner-1")

    def test_like_toggles_and_counts(self):
        first = self.plaza.toggle_like(self.post["id"], "viewer-1")
        self.assertTrue(first["active"])
        self.assertEqual(first["count"], 1)
        again = self.plaza.toggle_like(self.post["id"], "viewer-1")
        self.assertFalse(again["active"])
        self.assertEqual(again["count"], 0, "再点一次取消，计数回到 0")

    def test_favorite_toggles_independently_of_like(self):
        self.plaza.toggle_like(self.post["id"], "viewer-1")
        fav = self.plaza.toggle_favorite(self.post["id"], "viewer-1")
        self.assertEqual(fav["count"], 1)
        detail = self.plaza.get_detail(self.post["slug"], viewer_id="viewer-1")
        self.assertTrue(detail["viewer_liked"])
        self.assertTrue(detail["viewer_faved"])

    def test_viewer_state_is_per_user(self):
        self.plaza.toggle_like(self.post["id"], "viewer-1")
        mine = self.plaza.get_detail(self.post["slug"], viewer_id="viewer-1")
        others = self.plaza.get_detail(self.post["slug"], viewer_id="viewer-2")
        self.assertTrue(mine["viewer_liked"])
        self.assertFalse(others["viewer_liked"])
        self.assertEqual(others["like_count"], 1, "计数是公共的")



class PlazaFavoriteListTests(unittest.TestCase):
    """我的收藏：收藏是引用，取消/停用后自动消失，列表带封面与作者。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "fav.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.plaza = PlazaService(self.db)
        trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                      owner_id="owner-1")
        self.trip_id = trip.id
        self.trips.commit_trip(self.trip_id)
        self.post = self.plaza.create_post(self.trip_id, "owner-1")

    def test_favorite_shows_up_in_my_list(self):
        self.plaza.toggle_favorite(self.post["id"], "viewer-1")
        result = self.plaza.list_favorites("viewer-1")
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["slug"], self.post["slug"])
        self.assertTrue(item["faved"])
        self.assertIn("collected_at", item)
        self.assertEqual(item["author"], "旅行者", "作者账号不存在时用默认称呼占位")

    def test_unfavorite_removes_from_list(self):
        self.plaza.toggle_favorite(self.post["id"], "viewer-1")
        self.plaza.toggle_favorite(self.post["id"], "viewer-1")
        self.assertEqual(self.plaza.list_favorites("viewer-1")["items"], [])

    def test_stopped_post_disappears_from_list(self):
        self.plaza.toggle_favorite(self.post["id"], "viewer-1")
        self.plaza.delete_post(self.post["id"], "owner-1")
        self.assertEqual(self.plaza.list_favorites("viewer-1")["items"], [],
                         "作者停止分享后，收藏里也不该再出现")

    def test_other_users_do_not_see_my_favorites(self):
        self.plaza.toggle_favorite(self.post["id"], "viewer-1")
        self.assertEqual(self.plaza.list_favorites("viewer-2")["items"], [])


class PlazaHeatAndShareLinkTests(unittest.TestCase):
    """收尾小项：热度时间衰减、对外分享壳页（og 标签）、收藏分页。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "heat.db"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(Path(self.temp.name) / "up")})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()
        self.trips = TripStoreService(self.db)
        self.plaza = PlazaService(self.db)
        self.trip_ids = []
        for _ in range(3):
            trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                          owner_id="owner-1")
            self.trips.commit_trip(trip.id)
            self.trip_ids.append(trip.id)

    def _post_with(self, trip_id, *, likes, favs, age_hours):
        post = self.plaza.create_post(trip_id, "owner-1")
        import sqlite3
        db = sqlite3.connect(self.db)
        try:
            db.execute("UPDATE plaza_posts SET like_count=?, fav_count=?, created_at=? WHERE id=?",
                       (likes, favs, int(time.time()) - int(age_hours * 3600), post["id"]))
            db.commit()
        finally:
            db.close()
        return post

    def test_heat_decays_with_age(self):
        """老帖攒了很多赞也会被新帖超过——这正是加衰减的目的。"""
        old = self._post_with(self.trip_ids[0], likes=40, favs=10, age_hours=240)
        fresh = self._post_with(self.trip_ids[1], likes=3, favs=1, age_hours=1)
        items = self.plaza.list_posts(sort="heat")["items"]
        self.assertEqual([item["id"] for item in items], [fresh["id"], old["id"]])
        latest = self.plaza.list_posts(sort="latest")["items"]
        self.assertEqual([item["id"] for item in latest], [fresh["id"], old["id"]],
                         "latest 仍按发布时间，不受热度影响")

    def test_heat_ranks_engagement_when_same_age(self):
        hot = self._post_with(self.trip_ids[0], likes=9, favs=3, age_hours=5)
        cold = self._post_with(self.trip_ids[1], likes=1, favs=0, age_hours=5)
        items = self.plaza.list_posts(sort="heat")["items"]
        self.assertEqual([item["id"] for item in items], [hot["id"], cold["id"]])

    def test_heat_score_is_monotonic_in_engagement(self):
        from app.services.plaza_service import heat_score
        now = int(time.time())
        self.assertGreater(heat_score(10, 0, now, now), heat_score(0, 0, now, now))
        self.assertGreater(heat_score(0, 2, now, now), heat_score(1, 0, now, now),
                           "收藏权重高于点赞")
        self.assertGreater(heat_score(5, 0, now, now), heat_score(5, 0, now - 48 * 3600, now))

    def test_share_url_points_at_og_shell_not_spa(self):
        post = self.plaza.create_post(self.trip_ids[0], "owner-1")
        self.assertEqual(post["share_url"], f"/share/p/{post['slug']}")
        self.assertEqual(post["url"], f"/plaza/s/{post['slug']}")
        item = self.plaza.list_posts()["items"][0]
        self.assertEqual(item["share_url"], f"/share/p/{post['slug']}")
        detail = self.plaza.get_detail(post["slug"])
        self.assertEqual(detail["share_url"], f"/share/p/{post['slug']}")

    def test_share_shell_has_open_graph_tags(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes import share
        from app.services import plaza_service as plaza_module

        post = self.plaza.create_post(self.trip_ids[0], "owner-1")
        app = FastAPI()
        app.include_router(share.router)
        with mock.patch.object(plaza_module, "plaza_service", self.plaza):
            client = TestClient(app)
            try:
                response = client.get(f"/share/p/{post['slug']}",
                                      headers={"host": "trip.example.com", "x-forwarded-proto": "https"})
            finally:
                client.close()
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn('property="og:title"', body)
        self.assertIn('property="og:description"', body)
        self.assertIn(f'https://trip.example.com/share/p/{post["slug"]}', body)
        self.assertIn(f'location.replace("/plaza/s/{post["slug"]}")', body,
                      "人类浏览器要跳回 SPA 详情页")

    def test_share_shell_404_after_stop(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes import share
        from app.services import plaza_service as plaza_module

        post = self.plaza.create_post(self.trip_ids[0], "owner-1")
        self.plaza.delete_post(post["id"], "owner-1")
        app = FastAPI()
        app.include_router(share.router)
        with mock.patch.object(plaza_module, "plaza_service", self.plaza):
            client = TestClient(app)
            try:
                response = client.get(f"/share/p/{post['slug']}")
            finally:
                client.close()
        self.assertEqual(response.status_code, 404)

    def test_favorites_pagination_reports_more(self):
        for trip_id in self.trip_ids:
            post = self.plaza.create_post(trip_id, "owner-1")
            self.plaza.toggle_favorite(post["id"], "viewer-1")
        first = self.plaza.list_favorites("viewer-1", limit=2)
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_more"])
        rest = self.plaza.list_favorites("viewer-1", limit=2, offset=first["next_offset"])
        self.assertEqual(len(rest["items"]), 1)
        self.assertFalse(rest["has_more"])
