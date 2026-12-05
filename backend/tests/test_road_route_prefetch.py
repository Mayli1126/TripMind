"""路线并发预取（方案 A）：请求数不变、QPS 仍受限、顺序解析命中缓存。

测试用假的 httpx 响应喂真实 _resolve，缓存读写与计数都走生产代码路径。
"""
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from app.models.geo import Location
from app.models.schemas import RouteLeg
from app.services import road_route_service as rrs
from app.services.road_route_service import RoadRouteResolver


def _loc(lng, lat):
    return Location(longitude=lng, latitude=lat)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    """最小 httpx.Client 替身：统计请求次数，按路径返回高德格式。"""

    calls = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        type(self).calls.append(url)
        if "transit" in url:
            return _FakeResponse({"status": "1", "route": {"taxi_cost": "26", "transits": [{
                "duration": "1080",
                "segments": [{"walking": {"distance": "300"},
                              "bus": {"buslines": [{"distance": "3200"}]}}]}]}})
        return _FakeResponse({"status": "1", "route": {"taxi_cost": "18", "paths": [
            {"duration": "780", "distance": "2600", "tolls": "0"}]}})


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        _FakeClient.calls = []
        rrs.reset_rate_limiter()
        rrs._CACHE.clear()
        self.settings = SimpleNamespace(
            road_routes_enabled=True, road_routes_max_seconds=12, road_routes_max_calls=24,
            road_routes_concurrency=4, road_routes_qps=50, amap_api_key="k", cache_enabled=False,
        )
        for patcher in (
            mock.patch("app.services.road_route_service.get_settings", return_value=self.settings),
            mock.patch("app.services.road_route_service.httpx.Client", _FakeClient),
            # provider_guard 还有一层按凭据的并发/间隔限制；这里绕开它，单测只验证预取并发本身
            mock.patch("app.infrastructure.provider_guard.map_http", lambda call: call()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(rrs._CACHE.clear)
        self.addCleanup(rrs.reset_rate_limiter)

    def _resolver(self):
        return RoadRouteResolver("杭州")

    def _legs(self, count=4):
        return [(_loc(120.10 + i * 0.01, 30.20), _loc(120.20, 30.25 + i * 0.01),
                 "2026-12-12", "10:00", "") for i in range(count)]

    def test_prefetch_fills_cache_then_reuses_it(self):
        resolver = self._resolver()
        self.assertEqual(resolver.prefetch(self._legs(4)), 4)
        self.assertEqual(len(_FakeClient.calls), 4)
        self.assertEqual(resolver.prefetch(self._legs(4)), 0, "同样的路段第二次应全部命中缓存")
        self.assertEqual(len(_FakeClient.calls), 4)

    def test_prefetch_dedupes_identical_legs(self):
        resolver = self._resolver()
        self.assertEqual(resolver.prefetch(self._legs(1) * 3), 1)
        self.assertEqual(len(_FakeClient.calls), 1)

    def test_sequential_resolve_after_prefetch_sends_no_request(self):
        resolver = self._resolver()
        resolver.prefetch(self._legs(2))
        before = len(_FakeClient.calls)
        start, end, date, time_s, pref = self._legs(2)[0]
        leg = resolver.resolve(start, end, date, time_s, pref)
        self.assertEqual(leg.source, "amap_route")
        self.assertEqual(len(_FakeClient.calls), before, "预取过的路段，顺序 resolve 不应再发请求")

    def test_prefetch_is_concurrent(self):
        resolver = self._resolver()

        original_get = _FakeClient.get

        def slow_get(self, url, params=None):
            time.sleep(0.2)
            return original_get(self, url, params)

        with mock.patch.object(_FakeClient, "get", slow_get):
            started = time.monotonic()
            resolver.prefetch(self._legs(4))
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.65, f"4 段并发应明显快于串行（实际 {elapsed:.2f}s）")

    def test_prefetch_counts_calls_once_per_leg(self):
        resolver = self._resolver()
        resolver.prefetch(self._legs(5))
        self.assertEqual(resolver.calls, 5)
        self.assertLessEqual(resolver.calls, self.settings.road_routes_max_calls)

    def test_missing_api_key_skips_prefetch(self):
        self.settings.amap_api_key = ""
        self.assertEqual(self._resolver().prefetch(self._legs(3)), 0)
        self.assertEqual(_FakeClient.calls, [])

    def test_cache_key_separates_mode_and_time_bucket(self):
        resolver = self._resolver()
        start, end, date, time_s, _ = self._legs(1)[0]
        morning = resolver._cache_key(start, end, date, "10:00", "")
        same_bucket = resolver._cache_key(start, end, date, "10:20", "")
        evening = resolver._cache_key(start, end, date, "18:00", "")
        drive = resolver._cache_key(start, end, date, "10:00", "自驾")
        self.assertEqual(morning, same_bucket, "同半小时内应命中同一缓存")
        self.assertNotEqual(morning, evening)
        self.assertNotEqual(morning, drive)


class RateLimiterTests(unittest.TestCase):
    def setUp(self):
        rrs.reset_rate_limiter()
        self.addCleanup(rrs.reset_rate_limiter)

    def test_slot_granted_within_deadline(self):
        self.assertTrue(rrs._acquire_slot(time.monotonic() + 1, 50))

    def test_slot_refused_once_deadline_passed(self):
        rrs.reset_rate_limiter()
        with mock.patch.object(rrs, "_TOKENS", 0.0), \
             mock.patch.object(rrs, "_LAST_REFILL", time.monotonic()):
            self.assertFalse(rrs._acquire_slot(time.monotonic(), 1),
                             "令牌不足且等待会超过截止时间时，应直接降级而不是睡到超时")


class SchedulePrefetchIntegrationTests(unittest.TestCase):
    def test_build_asks_resolver_to_prefetch_matching_legs(self):
        from app.models.schemas import Attraction, DayPlan, Hotel, TripPlan
        from app.services.itinerary_schedule_service import itinerary_schedule_service

        def attraction(name, lng, lat, minutes):
            return Attraction(name=name, address="某地址", description="介绍", location=_loc(lng, lat),
                              visit_duration=minutes, category="attraction")

        plan = TripPlan(city="杭州", start_date="2026-12-12", end_date="2026-12-13", overall_suggestions="建议", days=[
            DayPlan(date="2026-12-12", day_index=0, description="第一天", accommodation="某酒店",
                    hotel=Hotel(name="某酒店", location=_loc(120.18, 30.26)),
                    attractions=[attraction("西湖", 120.12, 30.22, 180),
                                 attraction("灵隐寺", 120.10, 30.24, 150)],
                    transportation="公共交通"),
            DayPlan(date="2026-12-13", day_index=1, description="第二天", accommodation="某酒店",
                    hotel=Hotel(name="某酒店", location=_loc(120.18, 30.26)),
                    attractions=[attraction("西溪", 120.06, 30.27, 150)],
                    transportation="公共交通"),
        ])

        class FakeResolver:
            def __init__(self):
                self.legs = []

            def prefetch(self, legs):
                self.legs.extend(legs)

            def resolve(self, start, end, date, time_s, preference=""):
                return RouteLeg(mode="transit", distance_km=3.2, duration_minutes=18, cost=5,
                                cost_unit="person", source="amap_route", is_estimated=False)

        resolver = FakeResolver()
        itinerary_schedule_service.build(plan, route_resolver=resolver)
        # D1：酒店→西湖、西湖→灵隐、灵隐→酒店；D2：酒店→西溪、西溪→酒店
        self.assertEqual(len(resolver.legs), 5)
        self.assertEqual({leg[2] for leg in resolver.legs}, {"2026-12-12", "2026-12-13"})
        self.assertTrue(all(leg[3] in {"10:00", "18:00"} for leg in resolver.legs))

    def test_resolver_without_prefetch_still_works(self):
        """测试替身只有 resolve 时不能报错——预取是可选能力。"""
        from app.models.schemas import Attraction, DayPlan, Hotel, TripPlan
        from app.services.itinerary_schedule_service import itinerary_schedule_service

        plan = TripPlan(city="杭州", start_date="2026-12-12", end_date="2026-12-12", overall_suggestions="建议", days=[
            DayPlan(date="2026-12-12", day_index=0, description="第一天", accommodation="某酒店",
                    hotel=Hotel(name="某酒店", location=_loc(120.18, 30.26)),
                    attractions=[Attraction(name="西湖", address="某地址", description="介绍",
                                            location=_loc(120.12, 30.22), visit_duration=180,
                                            category="attraction")],
                    transportation="公共交通"),
        ])

        class ResolveOnly:
            def resolve(self, *args, **kwargs):
                return RouteLeg(mode="transit", distance_km=1.0, duration_minutes=12, cost=2,
                                cost_unit="person", source="amap_route", is_estimated=False)

        itinerary_schedule_service.build(plan, route_resolver=ResolveOnly())
        self.assertEqual(len(plan.days[0].schedule), 3, "交通+景点+返回酒店")


if __name__ == "__main__":
    unittest.main()
