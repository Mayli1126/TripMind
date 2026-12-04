"""4c 分层召回测试：关键词打分、城市加权、层标签、预算上限、向量接口预留。"""
import unittest
import uuid

from app.services import memory_store
from app.services.conversation_store import layered_context, _cjk_bigrams, _recall_score


class RecallUnitTests(unittest.TestCase):
    def setUp(self):
        from tests import use_temp_db
        use_temp_db(self)
        memory_store.initialize()
        self.user = f"u_recall_{uuid.uuid4().hex[:10]}"

    def seed(self, *entries):
        for layer, content, confidence, city in entries:
            memory_store.add_entry(self.user, layer, content,
                                   confidence=confidence, city=city)

    def test_cjk_bigrams_extraction(self):
        terms = _cjk_bigrams("想去威海吃海鲜 fish")
        self.assertTrue({"威海", "海鲜", "想去", "fish", "海"} <= terms,
                        "应包含 bigram、unigram 与英文词")

    def test_matching_entry_recalled_others_not(self):
        self.seed(
            ("semantic", "偏爱海滨路线", 0.8, ""),
            ("semantic", "不爱爬山徒步", 0.8, ""),
        )
        text = layered_context(self.user, "威海", "想去海边玩水吃海鲜")
        self.assertIn("偏爱海滨路线", text)
        self.assertNotIn("不爱爬山徒步", text, "与指令无关的记忆不应召回")

    def test_city_specific_memory_included_for_matching_city(self):
        self.seed(("semantic", "想住海边民宿", 0.9, "威海"))
        text = layered_context(self.user, "威海市", "安排住宿")
        self.assertIn("想住海边民宿", text)
        self.assertIn("（威海）", text)

    def test_city_mismatched_memory_excluded(self):
        self.seed(("semantic", "想住海边民宿", 0.9, "三亚"))
        text = layered_context(self.user, "威海", "安排住宿")
        self.assertNotIn("想住海边民宿", text)

    def test_layer_labels_present(self):
        self.seed(("semantic", "不想排博物馆", 0.8, ""),
                  ("episodic", "去过刘公岛", 0.7, "威海"))
        text = layered_context(self.user, "威海", "威海 博物馆 刘公岛")
        # 引述式注入：语义记忆是历史言行记录而非画像断言（泛化判断留给推理模型）
        self.assertIn("[偏好记录]曾表示：不想排博物馆", text)
        self.assertIn("[经历]", text)

    def test_explicit_prefs_rendered_first(self):
        # 显式偏好走 preference_memories
        import time
        import uuid
        from app.infrastructure.database import application_database
        with application_database.connection() as db:
            db.execute(
                "INSERT INTO preference_memories (id, user_id, content, city, enabled, "
                "updated_at, category, value, polarity, expires_at, revision) "
                "VALUES (?, ?, ?, '', 1, ?, 'general', '', 'prefer', NULL, 0)",
                (f"pref_{uuid.uuid4().hex[:10]}", self.user, "绝对不吃辣", int(time.time())))
        self.seed(("semantic", "偏爱清淡饮食", 0.9, ""))
        text = layered_context(self.user, "", "饮食要清淡")
        self.assertLess(text.index("绝对不吃辣"), text.index("偏爱清淡饮食"),
                        "显式偏好必须排在推断记忆之前")

    def test_total_length_capped(self):
        for i in range(30):
            self.seed(("semantic", f"偏好条目{i}威海海鲜", 0.9, "威海"))
        text = layered_context(self.user, "威海", "威海海鲜大餐")
        self.assertLessEqual(len(text), 1600)

    def test_embedder_hook_blends_scores(self):
        self.seed(("semantic", "偏爱海鲜", 0.5, ""),
                  ("semantic", "爱逛公园", 0.5, ""))
        # 向量接口：把"爱逛公园"的相似度抬高，关键词命中率不变
        embedder = lambda content: 0.9 if "公园" in content else 0.05
        text = layered_context(self.user, "", "城市漫步", embedder=embedder)
        self.assertIn("爱逛公园", text)
        self.assertNotIn("偏爱海鲜", text)


class RecallScoringTests(unittest.TestCase):
    def test_zero_confidence_entry_ignored(self):
        entry = {"content": "威海", "layer": "semantic", "confidence": 0.0, "city": ""}
        self.assertEqual(_recall_score(entry, _cjk_bigrams("威海")), 0.0)

    def test_city_boost(self):
        city_entry = {"content": "住民宿", "layer": "semantic", "confidence": 0.5, "city": "威海"}
        plain_entry = {"content": "住民宿", "layer": "semantic", "confidence": 0.5, "city": ""}
        terms = _cjk_bigrams("民宿")
        self.assertGreater(_recall_score(city_entry, terms), _recall_score(plain_entry, terms))


if __name__ == "__main__":
    unittest.main()
