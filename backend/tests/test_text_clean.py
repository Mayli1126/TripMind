"""正文清洗：网页证据进介绍前必须去标签、去样板句、按句收口。"""
import unittest

from app.services.text_clean import clean_description, clean_reason, evidence_excerpt, plain_text


class PlainTextTests(unittest.TestCase):
    def test_html_tags_and_table_residue_are_removed(self):
        raw = "清河坊是老街。<table><tr><th>行程日</th><th>安排</th></tr><tr><td>D1</td><td>西湖</td></tr></table>晚上有小吃。"
        text = plain_text(raw)
        self.assertNotIn("<", text)
        self.assertNotIn("行程日</th>", text)
        self.assertIn("清河坊是老街。", text)

    def test_script_and_style_blocks_dropped_entirely(self):
        raw = "正文开头。<script>var a=1;</script>中间。<style>.x{color:red}</style>结尾。"
        text = plain_text(raw)
        self.assertNotIn("var a", text)
        self.assertNotIn("color:red", text)
        self.assertIn("正文开头", text)
        self.assertIn("结尾", text)

    def test_entities_unescaped_and_spaces_collapsed(self):
        text = plain_text("A&nbsp;&nbsp;B &amp; C\n\n D")
        self.assertEqual(text, "A B & C D")


class EvidenceExcerptTests(unittest.TestCase):
    def test_boilerplate_sentences_are_dropped(self):
        raw = ("打开网易新闻 查看精彩图片。上午游西湖，沿苏堤、断桥、花港观鱼一线慢走，"
               "导游会避开人流最密的路段。点击查看大图。")
        text = evidence_excerpt(raw)
        self.assertNotIn("网易新闻", text)
        self.assertNotIn("点击查看大图", text)
        self.assertIn("苏堤", text)

    def test_long_quote_cut_on_sentence_boundary(self):
        raw = "第一句介绍这里的历史与看点。" * 8
        text = evidence_excerpt(raw, limit=40)
        self.assertLessEqual(len(text), 41)
        self.assertTrue(text.endswith(("。", "…")), text)

    def test_clean_chinese_passes_through(self):
        raw = "城市近郊湿地，可乘船游水道、漫步绿林，适合放松休闲。"
        self.assertEqual(evidence_excerpt(raw), raw)

    def test_reason_helper_is_same_contract(self):
        self.assertEqual(clean_reason("<p>千年古刹与石窟造像并存。</p>"), "千年古刹与石窟造像并存。")


class DescriptionTests(unittest.TestCase):
    def test_reasons_joined_and_limited(self):
        raw = "；".join(["杭州核心人文湖景，苏堤、断桥一线串联。", "资料依据：" + "打开网易新闻 查看精彩图片。" * 3])
        text = clean_description(raw)
        self.assertNotIn("网易新闻", text)
        self.assertLessEqual(len(text), 240)

    def test_duplicate_separators_collapsed(self):
        self.assertEqual(clean_description("甲；；乙；;丙"), "甲；乙；丙")


class MaterializeIntegrationTests(unittest.TestCase):
    def test_attraction_description_has_no_web_residue(self):
        from app.models.candidate import CandidatePlace
        from app.models.geo import Location
        from app.services.day_pipeline_service import candidate_to_attraction

        candidate = CandidatePlace(
            candidate_id="web-1", canonical_name="清河坊历史文化特色街区", aliases=["清河坊"],
            city="杭州", address="河坊街", poi_id="B0TEST", location=Location(longitude=120.17, latitude=30.24),
            category="street", suitable_time="any", suggested_duration_minutes=120, fact_status="verified",
            recommendation_reasons=[
                "夜晚老街小吃与西湖灯光夜景结合，适合晚间逛吃与拍照。",
                "资料依据：附詳細位址、遊玩指南<table><tr><th>行程日</th><th>時間段</th></tr></table>"
                "打開網易新聞 查看精彩圖片。",
            ],
        )
        attraction = candidate_to_attraction(candidate)
        self.assertNotIn("<", attraction.description)
        self.assertNotIn("网易", attraction.description)
        self.assertIn("夜晚老街小吃", attraction.description)
        self.assertLessEqual(len(attraction.description), 240)


if __name__ == "__main__":
    unittest.main()
