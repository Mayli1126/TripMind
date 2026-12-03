"""预算区间回归：区间只做加法，不改变既有 total 语义；超支判定改用下限。

背景：住宿是档次估价、市内交通按人天估、未知门票原本直接不计入。
用一个本身有误差的单值去触发"降级酒店重新生成"，等于逼用户为误差买单。
"""
from datetime import datetime, timedelta
from unittest import TestCase

from app.models.schemas import Attraction, Budget, DayPlan, Hotel, Location, TripPlan, TripRequest
from app.services.trip_quality_service import TripQualityService


def make_request(**overrides) -> TripRequest:
    start = datetime.now().date() + timedelta(days=30)
    values = {
        "destination_only": True,
        "origin_city": "上海",
        "city": "北京",
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=1)).isoformat(),
        "travel_days": 2,
        "transportation": "high_speed_train",
        "accommodation": "舒适型酒店",
        "travelers": 2,
        "rooms": 1,
        "budget_limit": 1000,
    }
    values.update(overrides)
    return TripRequest(**values)


def make_plan(tickets=(100, 100), hotel_cost=500, hotel_average=None) -> TripPlan:
    """两日计划：每天一个景点、一晚住宿，金额可控便于手算区间。"""
    start = datetime.now().date() + timedelta(days=30)
    days = []
    for index, ticket in enumerate(tickets):
        days.append(DayPlan(
            date=(start + timedelta(days=index)).isoformat(),
            day_index=index,
            description="测试行程",
            transportation="公共交通",
            accommodation="舒适型酒店",
            hotel=Hotel(
                name="测试酒店",
                estimated_cost=hotel_cost,
                amap_average_cost=hotel_average,
                source="map_verified" if hotel_average is not None else "budget_placeholder",
            ),
            attractions=[Attraction(
                name=f"景点{index}",
                address="测试地址",
                location=Location(longitude=116.4, latitude=39.9),
                visit_duration=120,
                description="测试",
                ticket_price=ticket,
            )],
            meals=[],
        ))
    return TripPlan(
        city="北京", start_date=start.isoformat(), end_date=(start + timedelta(days=1)).isoformat(),
        days=days, overall_suggestions="测试",
    )


class BudgetRangeTests(TestCase):
    def setUp(self):
        self.service = TripQualityService()

    def test_range_brackets_point_estimate(self):
        budget = self.service.calculate_budget(make_plan(), make_request())
        self.assertLessEqual(budget.total_low, budget.total)
        self.assertLessEqual(budget.total, budget.total_high)
        self.assertIn("估算区间", budget.uncertainty_note)

    def test_unknown_ticket_only_raises_upper_bound(self):
        # 对照：把未知门票当成"确认免费"，两边只剩未知这一处差异
        free = self.service.calculate_budget(make_plan(tickets=(100, 0)), make_request())
        unknown = self.service.calculate_budget(make_plan(tickets=(100, None)), make_request())
        self.assertEqual(unknown.total, free.total)
        # 未知门票不进下限和 total，只在区间上限里按每人 60 元预留
        self.assertEqual(unknown.total_low, free.total_low)
        self.assertEqual(unknown.total_high - free.total_high, 1 * 2 * 60)

    def test_verified_hotel_average_narrows_range(self):
        estimated = self.service.calculate_budget(make_plan(), make_request())
        verified = self.service.calculate_budget(make_plan(hotel_average=500), make_request())
        estimated_width = estimated.total_high - estimated.total_low
        verified_width = verified.total_high - verified.total_low
        # 高德人均消费比档次估价硬，同样 500 的基数额度下浮动更小
        self.assertLess(verified_width, estimated_width)

    def test_lower_bound_exceeded_marks_over_budget(self):
        budget = self.service.calculate_budget(make_plan(), make_request(budget_limit=800))
        self.assertGreater(budget.total, 800)
        self.assertTrue(budget.over_budget)
        self.assertFalse(budget.budget_tight)

    def test_point_estimate_over_but_range_straddles_limit_is_only_tight(self):
        budget = self.service.calculate_budget(make_plan(), make_request(budget_limit=1000))
        self.assertGreater(budget.total, 1000)
        self.assertLessEqual(budget.total_low, 1000)
        self.assertFalse(budget.over_budget)
        self.assertTrue(budget.budget_tight)

    def test_upper_bound_within_limit_is_clean(self):
        budget = self.service.calculate_budget(make_plan(), make_request(budget_limit=5000))
        self.assertFalse(budget.over_budget)
        self.assertFalse(budget.budget_tight)

    def test_finalize_writes_tight_notice_without_alarming(self):
        result = self.service.finalize(make_plan(), make_request(budget_limit=1000))
        self.assertFalse(result.budget.over_budget)
        self.assertTrue(any("预算接近上限" in w for w in result.warnings))
        self.assertFalse(any("已超出预算上限" in w for w in result.warnings))


class LegacyBudgetTests(TestCase):
    """历史快照没有区间字段，判断必须退回单值，不能因为区间是 0 就放过超支。"""

    def test_missing_range_falls_back_to_total(self):
        legacy = Budget(total=2000, per_person=1000, over_budget=True, budget_limit=1000)
        self.assertEqual(legacy.estimate_low, 2000)
        self.assertEqual(legacy.estimate_high, 2000)

    def test_present_range_is_used(self):
        budget = Budget(total=1000, total_low=800, total_high=1200)
        self.assertEqual(budget.estimate_low, 800)
        self.assertEqual(budget.estimate_high, 1200)
