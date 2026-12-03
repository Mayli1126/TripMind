"""地点解析层测试：唯一实现 + 同名优先 + 不伪造坐标 + 领域模型转换。

验收点：
- 名称完全一致优先，没有精确命中才取第一条；
- 空结果、检索异常、缺坐标都按"没查到"处理，不降级成无坐标地点；
- 转换到 POIInfo / Attraction 时字段不丢、默认值符合原行为；
- 三个历史入口（打补丁 / 解析攻略 / 生成骨架）得到的结果一致。
"""

import unittest
from unittest import mock

from app.models.schemas import Location, POIInfo
from app.services.place_resolver import DEFAULT_VISIT_MINUTES, PlaceHit, resolve_place


def _poi(name: str, poi_id: str = "B000A1", type_: str = "风景名胜") -> POIInfo:
    return POIInfo(
        id=poi_id,
        name=name,
        type=type_,
        city_name="南京",
        type_code="110000",
        parent_poi_id="",
        address=f"{name}路1号",
        location=Location(longitude=118.79, latitude=32.05),
        tel="025-00000000",
        amap_average_cost=30.0,
    )


class ResolvePlaceTestCase(unittest.TestCase):
    def test_exact_name_wins_over_first_result(self):
        results = [_poi("鸡鸣寺地铁站", "B1"), _poi("鸡鸣寺", "B2")]
        with mock.patch("app.services.amap_service.AmapService.search_poi", return_value=results):
            hit = resolve_place("鸡鸣寺", "南京")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.poi_id, "B2")
        self.assertTrue(hit.exact)

    def test_falls_back_to_first_result_without_exact_match(self):
        results = [_poi("古鸡鸣寺", "B1"), _poi("鸡鸣寺景区", "B2")]
        with mock.patch("app.services.amap_service.AmapService.search_poi", return_value=results):
            hit = resolve_place("鸡鸣寺", "南京")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.poi_id, "B1")
        self.assertFalse(hit.exact)

    def test_empty_results_mean_not_found(self):
        with mock.patch("app.services.amap_service.AmapService.search_poi", return_value=[]):
            self.assertIsNone(resolve_place("不存在的地方", "南京"))

    def test_search_exception_is_not_treated_as_found(self):
        with mock.patch("app.services.amap_service.AmapService.search_poi", side_effect=RuntimeError("map down")):
            self.assertIsNone(resolve_place("鸡鸣寺", "南京"))

    def test_result_without_location_is_dropped(self):
        broken = _poi("鸡鸣寺")
        broken = broken.model_copy(update={"location": None})
        with mock.patch("app.services.amap_service.AmapService.search_poi", return_value=[broken]):
            self.assertIsNone(resolve_place("鸡鸣寺", "南京"))

    def test_blank_name_or_city_does_not_call_map(self):
        with mock.patch("app.services.amap_service.AmapService.search_poi") as search:
            self.assertIsNone(resolve_place("", "南京"))
            self.assertIsNone(resolve_place("鸡鸣寺", ""))
        search.assert_not_called()

    def test_citylimit_is_passed_through(self):
        with mock.patch("app.services.amap_service.AmapService.search_poi", return_value=[_poi("鸡鸣寺")]) as search:
            resolve_place("鸡鸣寺", "南京", citylimit=False)
        self.assertEqual(search.call_args.args, ("鸡鸣寺", "南京", False))


class PlaceHitConversionTestCase(unittest.TestCase):
    def _hit(self) -> PlaceHit:
        return PlaceHit(
            name="鸡鸣寺",
            poi_id="B000A1",
            location=Location(longitude=118.79, latitude=32.05),
            address="鸡鸣寺路1号",
            category="风景名胜",
            city_name="南京",
            type_code="110000",
            parent_poi_id="",
            tel="025-00000000",
            amap_average_cost=30.0,
            exact=True,
        )

    def test_to_poi_info_keeps_all_fields(self):
        poi = self._hit().to_poi_info()
        self.assertIsInstance(poi, POIInfo)
        self.assertEqual(poi.id, "B000A1")
        self.assertEqual(poi.name, "鸡鸣寺")
        self.assertEqual(poi.type, "风景名胜")
        self.assertEqual(poi.city_name, "南京")
        self.assertEqual(poi.address, "鸡鸣寺路1号")
        self.assertEqual(poi.location.longitude, 118.79)
        self.assertEqual(poi.tel, "025-00000000")
        self.assertEqual(poi.amap_average_cost, 30.0)

    def test_to_attraction_uses_original_defaults(self):
        attraction = self._hit().to_attraction()
        self.assertEqual(attraction.visit_duration, DEFAULT_VISIT_MINUTES)
        self.assertEqual(attraction.description, "来自高德地图检索")
        self.assertEqual(attraction.poi_id, "B000A1")
        self.assertEqual(attraction.category, "风景名胜")

    def test_to_attraction_falls_back_to_generic_category(self):
        hit = PlaceHit(name="小店", poi_id="B9", location=Location(longitude=1, latitude=1))
        attraction = hit.to_attraction()
        self.assertEqual(attraction.category, "景点")
        self.assertEqual(attraction.address, "")


class LegacyEntryPointsTestCase(unittest.TestCase):
    """三个历史入口必须继续返回各自约定的模型，且走同一套解析。"""

    def test_patch_service_returns_poi_info(self):
        from app.services import patch_service

        with mock.patch(
            "app.services.patch_service.resolve_place",
            return_value=PlaceHit(name="鸡鸣寺", poi_id="B2", location=Location(longitude=1, latitude=1)),
        ):
            result = patch_service._search_poi("鸡鸣寺", "南京")
        self.assertIsInstance(result, POIInfo)
        self.assertEqual(result.id, "B2")

    def test_guide_extract_returns_poi_info(self):
        from app.services import guide_extract_service

        with mock.patch(
            "app.services.guide_extract_service.resolve_place",
            return_value=PlaceHit(name="鸡鸣寺", poi_id="B3", location=Location(longitude=1, latitude=1)),
        ):
            result = guide_extract_service._search_poi("鸡鸣寺", "南京")
        self.assertIsInstance(result, POIInfo)
        self.assertEqual(result.id, "B3")

    def test_day_pipeline_returns_attraction(self):
        from app.services import day_pipeline_service

        with mock.patch(
            "app.services.day_pipeline_service.resolve_place",
            return_value=PlaceHit(name="鸡鸣寺", poi_id="B4", location=Location(longitude=1, latitude=1)),
        ):
            result = day_pipeline_service._search_poi("鸡鸣寺", "南京")
        self.assertEqual(result.poi_id, "B4")
        self.assertEqual(result.visit_duration, DEFAULT_VISIT_MINUTES)

    def test_all_three_agree_on_miss(self):
        from app.services import day_pipeline_service, guide_extract_service, patch_service

        with mock.patch("app.services.patch_service.resolve_place", return_value=None), \
             mock.patch("app.services.guide_extract_service.resolve_place", return_value=None), \
             mock.patch("app.services.day_pipeline_service.resolve_place", return_value=None):
            self.assertIsNone(patch_service._search_poi("不存在", "南京"))
            self.assertIsNone(guide_extract_service._search_poi("不存在", "南京"))
            self.assertIsNone(day_pipeline_service._search_poi("不存在", "南京"))


if __name__ == "__main__":
    unittest.main()
