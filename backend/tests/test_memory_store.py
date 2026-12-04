"""分层长期记忆存储测试：CRUD、去重、上限淘汰、过期、用户隔离。"""
import time
import unittest
import uuid

from app.services import memory_store


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        from tests import use_temp_db
        use_temp_db(self)
        memory_store.initialize()
        self.user = f"u_{uuid.uuid4().hex[:10]}"

    def test_add_and_get_roundtrip(self):
        row = memory_store.add_entry(self.user, "semantic", "不吃辣", confidence=0.8)
        self.assertEqual(row["layer"], "semantic")
        self.assertEqual(row["content"], "不吃辣")
        self.assertEqual(row["source"], "inferred")
        self.assertTrue(row["enabled"])
        listed = memory_store.entries(self.user, layer="semantic")
        self.assertEqual([r["id"] for r in listed], [row["id"]])

    def test_invalid_layer_rejected(self):
        with self.assertRaises(ValueError):
            memory_store.add_entry(self.user, "episodic2", "内容")

    def test_empty_content_rejected(self):
        with self.assertRaises(ValueError):
            memory_store.add_entry(self.user, "semantic", "   ")

    def test_confidence_range_rejected(self):
        with self.assertRaises(ValueError):
            memory_store.add_entry(self.user, "semantic", "内容", confidence=1.5)

    def test_dedup_updates_existing_instead_of_duplicating(self):
        first = memory_store.add_entry(self.user, "semantic", " 不 吃 辣 ", confidence=0.6)
        again = memory_store.add_entry(self.user, "semantic", "不吃辣", confidence=0.9)
        self.assertEqual(again["id"], first["id"], "归一化后同内容应命中同一条")
        # 置信度策略：重复出现走升格下限 0.85（首录已被 0.6 封顶，LLM 单次打分不可信）
        self.assertGreaterEqual(again["confidence"], 0.85)
        self.assertEqual(len(memory_store.entries(self.user, layer="semantic")), 1)

    def test_layer_isolation_in_dedup(self):
        memory_store.add_entry(self.user, "semantic", "海边")
        memory_store.add_entry(self.user, "episodic", "海边")
        self.assertEqual(len(memory_store.entries(self.user)), 2, "不同层不算重复")

    def test_expired_entries_hidden(self):
        memory_store.add_entry(self.user, "episodic", "这几天赶飞机",
                               expires_at=int(time.time()) - 10)
        self.assertEqual(memory_store.entries(self.user), [])

    def test_city_normalized(self):
        row = memory_store.add_entry(self.user, "semantic", "想住海边", city="威海市")
        self.assertEqual(row["city"], "威海")

    def test_quota_eviction_keeps_cap(self):
        for i in range(memory_store.MAX_ENTRIES_PER_USER):
            memory_store.add_entry(self.user, "semantic", f"偏好{i}", confidence=0.3)
        memory_store.add_entry(self.user, "semantic", "高置信新条目", confidence=0.95)
        listed = memory_store.entries(self.user, layer="semantic")
        self.assertEqual(len(listed), memory_store.MAX_ENTRIES_PER_USER)
        contents = {r["content"] for r in listed}
        self.assertIn("高置信新条目", contents, "新条目应保留")
        self.assertNotIn("偏好0", contents, "置信度最低最旧的应被淘汰")

    def test_delete_is_user_scoped(self):
        row = memory_store.add_entry(self.user, "procedural", "常删博物馆类")
        other = f"u_{uuid.uuid4().hex[:10]}_b"
        self.assertFalse(memory_store.delete_entry(other, row["id"]))
        self.assertTrue(memory_store.delete_entry(self.user, row["id"]))
        self.assertEqual(memory_store.entries(self.user), [])

    def test_entries_by_layer_groups(self):
        memory_store.add_entry(self.user, "semantic", "不吃辣")
        memory_store.add_entry(self.user, "procedural", "爱下午留白")
        grouped = memory_store.entries_by_layer(self.user)
        self.assertEqual(set(grouped), set(memory_store.LAYERS))
        self.assertEqual(len(grouped["semantic"]), 1)
        self.assertEqual(len(grouped["procedural"]), 1)
        self.assertEqual(grouped["episodic"], [])


if __name__ == "__main__":
    unittest.main()


class MemoryLayersApiTests(unittest.TestCase):
    """透明度 API：分层列出与删除，走完整鉴权路由。"""

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from tempfile import TemporaryDirectory
        from pathlib import Path as _Path
        from unittest import mock as _mock
        from app.api.auth import AuthMiddleware
        from app.api.routes import auth, library
        from app.services.auth_service import auth_service
        from app.infrastructure.database import application_database

        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = _mock.patch.object(application_database, "path",
                                     _Path(self.temp.name) / "memory_api.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        memory_store.initialize()
        auth_service.initialize()
        auth_service.create_user("mem-admin", "fixture-password", role="admin")
        self.user = auth_service.create_user("mem-user", "fixture-password")
        app = FastAPI()
        app.add_middleware(AuthMiddleware)
        app.include_router(auth.router, prefix="/api")
        app.include_router(library.router, prefix="/api")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.client.post("/api/auth/login",
                         json={"username": "mem-user", "password": "fixture-password"})

    def test_login_required(self):
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/library/memories/layers").status_code, 401)

    def test_layers_listing_and_delete_roundtrip(self):
        row = memory_store.add_entry(self.user["id"], "episodic", "12月去过威海",
                                     confidence=0.7, city="威海", trip_id="trip-1")
        listing = self.client.get("/api/library/memories/layers")
        self.assertEqual(listing.status_code, 200)
        grouped = listing.json()
        self.assertEqual(grouped["episodic"][0]["content"], "12月去过威海")
        self.assertEqual(grouped["episodic"][0]["trip_id"], "trip-1")
        self.assertEqual(grouped["semantic"], [])

        deleted = self.client.delete(f"/api/library/memories/layers/{row['id']}")
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(self.client.get("/api/library/memories/layers").json()["episodic"], [])

    def test_delete_missing_returns_404(self):
        response = self.client.delete("/api/library/memories/layers/nonexistent-id")
        self.assertEqual(response.status_code, 404)


class ConfidencePolicyTests(unittest.TestCase):
    """宁窄勿宽：语义记忆首录封顶 0.6，同类表达再次出现升格 0.85+。"""

    def setUp(self):
        from tests import use_temp_db
        use_temp_db(self)
        memory_store.initialize()
        self.user = f"u_conf_{uuid.uuid4().hex[:10]}"

    def test_first_semantic_entry_capped_at_06(self):
        row = memory_store.add_entry(self.user, "semantic", "不想排博物馆", confidence=0.95)
        self.assertEqual(row["confidence"], 0.6, "单次表达不配写成强画像")

    def test_episodic_not_capped(self):
        row = memory_store.add_entry(self.user, "episodic", "去过威海", confidence=0.8)
        self.assertEqual(row["confidence"], 0.8, "情景记忆来自用户确认的事实")

    def test_repeat_promotes_to_085(self):
        memory_store.add_entry(self.user, "semantic", "不想排博物馆", confidence=0.6)
        again = memory_store.add_entry(self.user, "semantic", "不想排博物馆", confidence=0.5)
        self.assertGreaterEqual(again["confidence"], 0.85, "同类表达再现应升格")

    def test_evidence_stored_and_kept_on_dedup(self):
        first = memory_store.add_entry(self.user, "semantic", "不想排博物馆",
                                       confidence=0.6, evidence="别排博物馆太无聊")
        self.assertEqual(first["evidence"], "别排博物馆太无聊")
        again = memory_store.add_entry(self.user, "semantic", "不想排博物馆",
                                       confidence=0.5, evidence="这次别排博物馆")
        self.assertEqual(again["evidence"], "这次别排博物馆", "证据应随最新表达更新")
