"""plan_query_cache：候选池（请求画像 key）与天气短缓存的命中/过期/关闭行为。"""
import json
import os
import unittest
from datetime import date, timedelta
from unittest import mock

from app.graphs import planning_graph as pg
from app.infrastructure.database import application_database
from app.models.schemas import TripRequest
from app.services.plan_cache_service import cache_get, cache_put, candidates_key


def _request(**over) -> TripRequest:
    start = (date.today() + timedelta(days=30)).isoformat()
    end = (date.today() + timedelta(days=32)).isoformat()
    base = dict(destination_only=False, origin_city="上海", city="威海",
                start_date=start, end_date=end, travel_days=3,
                transportation="high_speed_train", accommodation="舒适型酒店",
                budget_limit=3000, pace="balanced",
                preferences=["海滨", "美食"], free_text_input="想看海，吃海鲜！")
    base.update(over)
    return TripRequest(**base)


class CandidatesKeyTests(unittest.TestCase):
    def test_normalized_requirements_hit_same_key(self):
        a = candidates_key(_request(free_text_input="想看海， 吃海鲜！"))
        b = candidates_key(_request(free_text_input="想 看 海 吃海鲜"))
        self.assertEqual(a, b)

    def test_profile_change_misses(self):
        base = candidates_key(_request())
        self.assertNotEqual(base, candidates_key(_request(free_text_input="带老人出行，不爬山")))
        self.assertNotEqual(base, candidates_key(_request(preferences=["亲子"])))
        self.assertNotEqual(base, candidates_key(_request(city="青岛")))
        self.assertNotEqual(base, candidates_key(_request(pace="relaxed")))


def _enable_cache(testcase):
    """本模块专测缓存语义：局部开启（全局默认被 tests/__init__ 关闭）。"""
    patcher = mock.patch.dict(os.environ, {"PLAN_CACHE_ENABLED": "true"})
    patcher.start()
    testcase.addCleanup(patcher.stop)


class CacheRoundTripTests(unittest.TestCase):
    def setUp(self):
        _enable_cache(self)

    def test_put_get_roundtrip_and_expiry(self):
        cache_put("weather", "威海", {"weather": "晴，8℃"})
        self.assertEqual(cache_get("weather", "威海"), {"weather": "晴，8℃"})
        with application_database.connection() as db:
            db.execute("UPDATE plan_query_cache SET expires=? WHERE kind='weather' AND key='威海'",
                       (0.0,))
        self.assertIsNone(cache_get("weather", "威海"))

    def test_disabled_cache_returns_none(self):
        cache_put("weather", "青岛", {"weather": "雨"})
        with mock.patch("app.services.plan_cache_service.cache_enabled", return_value=False):
            self.assertIsNone(cache_get("weather", "青岛"))


def _fake_planner():
    planner = mock.Mock()
    planner.report_progress = mock.Mock()
    return planner


class PoiResearchCacheTests(unittest.TestCase):
    def setUp(self):
        _enable_cache(self)
        with application_database.connection() as db:
            db.execute("DELETE FROM plan_query_cache")

    def test_hit_skips_research(self):
        request = _request()
        cache_put("candidates", candidates_key(request),
                  {"candidates": [{"candidate_id": "web-x", "canonical_name": "刘公岛",
                                   "city": "威海", "user_choice": "optional"}]})
        planner = _fake_planner()
        with mock.patch.object(pg, "_get_planner", return_value=planner), \
             mock.patch("app.services.baidu_search_service.BaiduSearchService",
                        return_value=mock.Mock(configured=True)), \
             mock.patch.object(pg, "research_tourism") as research:
            result = pg.poi_research_node({"request": request, "context": {}}, None)
        research.assert_not_called()
        self.assertEqual(result["context"]["tourism_candidates"][0]["canonical_name"], "刘公岛")
        self.assertNotIn("tourism_error", result["context"])

    def test_miss_runs_research_and_fills_cache(self):
        request = _request()
        planner = _fake_planner()
        candidate = mock.Mock(model_dump=mock.Mock(return_value={"candidate_id": "web-y"}))
        with mock.patch.object(pg, "_get_planner", return_value=planner), \
             mock.patch("app.services.baidu_search_service.BaiduSearchService",
                        return_value=mock.Mock(configured=True)), \
             mock.patch.object(pg, "research_tourism",
                               return_value=([candidate], "<草案/>")) as research:
            result = pg.poi_research_node({"request": request, "context": {}}, None)
        research.assert_called_once()
        self.assertEqual(result["context"]["tourism_candidates"], [{"candidate_id": "web-y"}])
        self.assertEqual(cache_get("candidates", candidates_key(request))["candidates"],
                         [{"candidate_id": "web-y"}])


class WeatherCacheTests(unittest.TestCase):
    def setUp(self):
        _enable_cache(self)
        with application_database.connection() as db:
            db.execute("DELETE FROM plan_query_cache")

    def test_hit_skips_agent(self):
        request = _request()
        cache_put("weather", "威海", {"weather": "多云转晴"})
        planner = _fake_planner()
        with mock.patch.object(pg, "_get_planner", return_value=planner):
            result = pg.weather_research_node({"request": request, "context": {}}, None)
        planner.run_agent_safely.assert_not_called()
        self.assertEqual(result["context"]["weather"], "多云转晴")

    def test_degraded_result_not_cached(self):
        request = _request()
        planner = _fake_planner()
        planner.run_agent_safely.return_value = ("天气查询暂不可用", "天气查询未完成：超时。")
        with mock.patch.object(pg, "_get_planner", return_value=planner):
            pg.weather_research_node({"request": request, "context": {}}, None)
        self.assertIsNone(cache_get("weather", "威海"))

    def test_success_result_cached(self):
        request = _request()
        planner = _fake_planner()
        planner.run_agent_safely.return_value = ("多云，8-14℃", None)
        with mock.patch.object(pg, "_get_planner", return_value=planner):
            result = pg.weather_research_node({"request": request, "context": {}}, None)
        self.assertEqual(result["context"]["weather"], "多云，8-14℃")
        self.assertEqual(cache_get("weather", "威海"), {"weather": "多云，8-14℃"})


if __name__ == "__main__":
    unittest.main()
