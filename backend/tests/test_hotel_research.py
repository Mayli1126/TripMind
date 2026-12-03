"""快速酒店检索离线回归；不调用真实高德或模型。"""
import unittest
from unittest.mock import Mock, patch
from datetime import date, timedelta

from app.models.schemas import TripRequest, POIInfo, Location, DayPlan, TripPlan, Hotel
from app.services.amap_service import AmapService
from app.services.hotel_research_service import (
    _is_accommodation, bind_hotels_to_plan, research_hotels, resolve_named_hotel,
)
from app.services.place_resolver import PlaceHit
from app.services.price_reference_service import enrich_amap_costs, enrich_llm_estimates
from app.graphs import planning_graph as pg


def request():
    day = (date.today() + timedelta(days=7)).isoformat()
    return TripRequest(city="北京", start_date=day, end_date=day, travel_days=1,
                       transportation="公共交通", accommodation="舒适型酒店")


def poi(index=1, **changes):
    values = dict(id=f"H{index}", name=f"酒店{index}", city_name="北京市", type="住宿服务;宾馆酒店",
                  type_code="100100", address="北京某街", location=Location(longitude=116.4, latitude=39.9))
    values.update(changes)
    return POIInfo(**values)


class HotelResearchTests(unittest.TestCase):
    def test_single_query_filters_wrong_city_duplicates_and_keeps_five(self):
        amap = Mock()
        amap.search_hotel_pois.return_value = [poi(city_name="天津市"), poi(type="停车场", type_code="150900"),
            poi(), poi(), *[poi(i) for i in range(2, 9)]]
        hotels, warning = research_hotels(request(), amap)
        amap.search_hotel_pois.assert_called_once_with("酒店", "北京")
        self.assertIsNone(warning)
        self.assertEqual(len(hotels), 5)
        self.assertTrue(all(h.poi_id and h.location and h.price_policy == "budget_only" for h in hotels))
        self.assertTrue(all(h.amap_average_cost is None for h in hotels))

    def test_hotel_http_path_is_bounded_to_one_attempt(self):
        import requests
        amap = AmapService()
        with patch("app.services.amap_service.requests.get", side_effect=requests.Timeout()) as get, \
             patch("app.services.amap_service._wait_for_amap_poi_slot"), \
             patch("app.infrastructure.provider_guard.map_http", side_effect=lambda call: call()):
            with self.assertRaises(RuntimeError):
                amap.search_hotel_pois("酒店", "北京")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["timeout"], 5)

    def test_query_failure_does_not_retry_or_call_agent(self):
        planner = Mock()
        with patch.object(pg, "_get_planner", return_value=planner), patch.object(pg, "research_hotels", return_value=([], "酒店待确认")):
            result = pg.hotel_research_node({"request": request()}, {})
        planner.run_agent_safely.assert_not_called()
        self.assertEqual(result["context"]["hotel_candidates"], [])
        self.assertTrue(result["warnings"])
        amap = Mock()
        amap.search_hotel_pois.side_effect = TimeoutError()
        hotels, warning = research_hotels(request(), amap)
        self.assertEqual(hotels, [])
        self.assertTrue(warning)
        self.assertEqual(amap.search_hotel_pois.call_count, 1)

    def test_real_hotel_binding_and_no_price_enrichment_requests(self):
        amap = Mock()
        amap.search_hotel_pois.return_value = [poi()]
        req = request()
        hotels, _ = research_hotels(req, amap)
        plan = TripPlan(city=req.city, start_date=req.start_date, end_date=req.end_date, days=[
            DayPlan(date=req.start_date, day_index=0, description="一天", transportation="公共交通",
                    accommodation=req.accommodation, attractions=[], meals=[])], overall_suggestions="建议")
        bind_hotels_to_plan(plan, req, [h.model_dump(mode="json") for h in hotels])
        self.assertEqual(plan.days[0].hotel.poi_id, "H1")
        self.assertEqual(plan.days[0].hotel.address, "北京某街")
        with patch("app.services.amap_service.AmapService._search_poi_cached_direct") as query, \
             patch("app.services.llm_service.get_llm") as llm:
            enrich_amap_costs(plan)
            enrich_llm_estimates(plan, req)
        query.assert_not_called()
        llm.assert_not_called()
        # 已核实的酒店不会被后续空候选抹掉
        bind_hotels_to_plan(plan, req, [])
        self.assertEqual(plan.days[0].hotel.poi_id, "H1")
        # 全新计划 + 无候选：只能是显式占位，不留城市名当地址
        empty = TripPlan(city=req.city, start_date=req.start_date, end_date=req.end_date, days=[
            DayPlan(date=req.start_date, day_index=0, description="一天", transportation="公共交通",
                    accommodation=req.accommodation, attractions=[], meals=[])], overall_suggestions="建议")
        bind_hotels_to_plan(empty, req, [])
        self.assertIsNone(empty.days[0].hotel.location)
        self.assertGreater(empty.days[0].hotel.estimated_cost, 0)
        self.assertEqual(empty.days[0].hotel.source, "budget_placeholder")
        self.assertEqual(empty.days[0].hotel.address, "")
        self.assertIn("住宿预算", empty.days[0].hotel.name)
        self.assertTrue(any("【住宿核实】" in w for w in empty.warnings))


class HotelIdentityTests(unittest.TestCase):
    """酒店来源必须可判定：核实过的才展示地址，其余显式标未核实。"""

    def plan_with_hotel(self, name):
        req = request()
        return req, TripPlan(city=req.city, start_date=req.start_date, end_date=req.end_date, days=[
            DayPlan(date=req.start_date, day_index=0, description="一天", transportation="公共交通",
                    accommodation=req.accommodation, attractions=[],
                    hotel=Hotel(name=name, type=req.accommodation, estimated_cost=500, source="model_named"))],
            overall_suggestions="建议")

    def test_name_containment_matches_verified_candidate(self):
        req, plan = self.plan_with_hotel("酒店1（东门店）")
        amap = Mock()
        amap.search_hotel_pois.return_value = [poi()]
        hotels, _ = research_hotels(req, amap)
        bind_hotels_to_plan(plan, req, [h.model_dump(mode="json") for h in hotels])
        self.assertEqual(plan.days[0].hotel.name, "酒店1")
        self.assertEqual(plan.days[0].hotel.source, "map_verified")
        self.assertEqual(plan.days[0].hotel.address, "北京某街")
        self.assertFalse(any("【住宿核实】" in w for w in plan.warnings))

    def test_unknown_name_falls_back_to_verified_candidate_with_warning(self):
        req, plan = self.plan_with_hotel("凭空大酒店")
        amap = Mock()
        amap.search_hotel_pois.return_value = [poi()]
        hotels, _ = research_hotels(req, amap)
        bind_hotels_to_plan(plan, req, [h.model_dump(mode="json") for h in hotels])
        self.assertEqual(plan.days[0].hotel.name, "酒店1")
        self.assertEqual(plan.days[0].hotel.source, "map_verified")
        self.assertTrue(any("凭空大酒店" in w for w in plan.warnings))

    def test_model_named_kept_but_address_and_poi_cleared_without_candidates(self):
        req, plan = self.plan_with_hotel("凭空大酒店")
        with patch("app.services.hotel_research_service.resolve_named_hotel", return_value=None):
            bind_hotels_to_plan(plan, req, [])
        hotel = plan.days[0].hotel
        self.assertEqual(hotel.name, "凭空大酒店")
        self.assertEqual(hotel.source, "model_named")
        self.assertEqual(hotel.address, "")
        self.assertIsNone(hotel.location)
        self.assertEqual(hotel.poi_id, "")
        self.assertTrue(any("位置未在地图核实" in w or "未能在地图核实" in w for w in plan.warnings))

    def test_model_named_hotel_resolved_from_map_keeps_real_address(self):
        req, plan = self.plan_with_hotel("金陵饭店")
        verified = Hotel(
            name="金陵饭店", address="南京鼓楼区汉中路2号", poi_id="B9",
            location=Location(longitude=118.77, latitude=32.04), source="map_verified",
        )
        with patch("app.services.hotel_research_service.resolve_named_hotel", return_value=verified):
            bind_hotels_to_plan(plan, req, [])
        hotel = plan.days[0].hotel
        self.assertEqual(hotel.source, "map_verified")
        self.assertEqual(hotel.address, "南京鼓楼区汉中路2号")
        self.assertEqual(hotel.poi_id, "B9")
        self.assertFalse(any("【住宿核实】" in w for w in plan.warnings))

    def test_same_name_restaurant_is_not_treated_as_hotel(self):
        restaurant = PlaceHit(
            name="金陵饭店", poi_id="F1", location=Location(longitude=118.7, latitude=32.0),
            category="餐饮服务;中餐厅", type_code="050100",
        )
        inn = PlaceHit(
            name="金陵饭店", poi_id="H1", location=Location(longitude=118.7, latitude=32.0),
            category="住宿服务;宾馆酒店", type_code="100100",
        )
        self.assertFalse(_is_accommodation(restaurant))
        self.assertTrue(_is_accommodation(inn))

    def test_resolved_hotel_keeps_address_but_not_per_capita_price(self):
        # 地图核实只解决"在哪"，不解决"多少钱"：人均消费乘人数会变成双倍房费
        hit = PlaceHit(
            name="金陵饭店", poi_id="B9", location=Location(longitude=118.77, latitude=32.04),
            address="南京鼓楼区汉中路2号", category="住宿服务;宾馆酒店", type_code="100100",
            amap_average_cost=300,
        )
        with patch("app.services.place_resolver.resolve_place", return_value=hit):
            hotel = resolve_named_hotel("金陵饭店", "南京", "舒适型酒店", 500)
        self.assertEqual(hotel.source, "map_verified")
        self.assertEqual(hotel.address, "南京鼓楼区汉中路2号")
        self.assertEqual(hotel.poi_id, "B9")
        self.assertIsNone(hotel.amap_average_cost)
        self.assertEqual(hotel.estimated_cost, 500)

    def test_hotel_placeholder_has_no_borrowed_city_address(self):
        from app.services.day_pipeline_service import _hotel_for
        req = request()
        blank = _hotel_for(req, "")
        named = _hotel_for(req, "某酒店")
        self.assertEqual(blank.source, "budget_placeholder")
        self.assertEqual(blank.address, "")
        self.assertNotIn(req.city, blank.name)
        self.assertEqual(named.source, "model_named")
        self.assertEqual(named.address, "")
