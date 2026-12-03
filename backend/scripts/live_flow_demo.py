"""一次性真实流程演示：威海三天规划 + 修订重排，全程打点计时。

用法（backend 目录）：
    REDIS_ENABLED=false ./venv/Scripts/python.exe scripts/live_flow_demo.py
输出：阶段耗时时间线 + 每日行程（含各景点游览时长与时间轴）+ 修订 diff。
JSON 结果落盘 evaluation/reports/live_flow_demo.json。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.graphs.planning_graph import PlanningWaitingInput, run_planning_graph
from app.graphs.revision_graph import run_revision_graph
from app.models.schemas import TripRequest

T0 = time.monotonic()
EVENTS: list[dict] = []
LAST_STATUS: dict[str, str] = {}
STAGE_START: dict[str, float] = {}
STAGES: list[dict] = []


def callback(source: str):
    def _cb(*args):
        now = round(time.monotonic() - T0, 2)
        percent = args[0] if args else None
        status = str(args[1]) if len(args) > 1 else ""
        message = str(args[2]) if len(args) > 2 else ""
        EVENTS.append({"source": source, "t": now, "percent": percent, "status": status, "message": message})
        key = source
        if status and status != LAST_STATUS.get(key):
            if key in STAGE_START:
                STAGES.append({
                    "source": key, "status": LAST_STATUS[key],
                    "seconds": round(now - STAGE_START[key], 2),
                })
            STAGE_START[key] = now
            LAST_STATUS[key] = status
    return _cb


def print_plan(plan, title: str):
    print(f"\n===== {title} =====")
    if plan is None:
        print("（无计划返回）")
        return
    print(f"目的地：{plan.city}  {plan.start_date} ~ {plan.end_date}  状态：{plan.revision_status}")
    if plan.budget:
        print(f"预算估算：¥{plan.budget.total}（人均 ¥{plan.budget.per_person}）")
    for day in plan.days:
        print(f"\n【第{day.day_index + 1}天 {day.date}】{day.description or day.theme or ''}")
        cursor = 0
        for a in day.attractions:
            slot = ""
            if day.schedule:
                for s in day.schedule:
                    sid = getattr(s, "stable_id", None) or getattr(s, "attraction_stable_id", None)
                    if sid == a.stable_id:
                        start = getattr(s, "start_time", "") or getattr(s, "start", "")
                        end = getattr(s, "end_time", "") or getattr(s, "end", "")
                        slot = f" {start}-{end}" if (start and end) else ""
            ticket = f"，门票¥{a.ticket_price}" if a.ticket_price else ""
            print(f"  {cursor:>2}. [{a.stable_id}] {a.name} — 游览{a.visit_duration}分钟{ticket}{slot}")
            cursor += 1
        print(f"  当日合计：游览{day.visit_minutes}分钟 + 交通{day.transport_minutes}分钟")
    if plan.revision_diff:
        print("\n----- 修订 diff -----")
        for c in plan.revision_diff:
            print(f"  [{c.op}] {c.title}: {c.detail}")
    for w in plan.warnings[-3:]:
        print(f"  (warning) {w}")


def main():
    # 诊断 sink：规划图内部的 initial_planner_rejected 等诊断没有 job 时会被丢弃，这里打印出来
    from app.services.planning_repair_service import _diagnostic_sink
    _diagnostic_sink.set(lambda d: print("DIAGNOSTIC:", json.dumps(d, ensure_ascii=False, default=str)[:2500], flush=True))

    # 真实异常定位：run_planning_graph 的 generic except 会 raise ... from None 吞掉根因，
    # 这里包一层 arrange_researched_plan 与 generate_plan 链路，打印完整 traceback
    import traceback
    import app.services.planner_arrangement_service as pas
    _orig_arrange = pas.arrange_researched_plan
    def _arrange_with_trace(*a, **k):
        try:
            return _orig_arrange(*a, **k)
        except Exception:
            print("!! arrange_researched_plan 异常堆栈：", flush=True)
            traceback.print_exc()
            raise
    pas.arrange_researched_plan = _arrange_with_trace

    # 诊断开关：把百度核验标记为未配置，generic except 会打印完整 traceback
    # （默认分支 raise ... from None 会吞掉根因）。
    if "--show-root-error" in sys.argv:
        import app.services.baidu_search_service as bss
        bss.BaiduSearchService.configured = False

    request = TripRequest(
        city="威海",
        start_date="2026-12-05",
        end_date="2026-12-07",
        travel_days=3,
        transportation="high_speed_train",
        accommodation="舒适型酒店",
        travelers=2,
        budget_limit=6000,
        preferences=["海滨", "休闲", "美食"],
        free_text_input="第一次去威海，想看海、吃海鲜，节奏不要太赶",
    )
    print("== 阶段一：威海三天规划 ==", flush=True)
    try:
        plan = run_planning_graph(request, callback("plan"), job_id="live-demo-weihai")
    except PlanningWaitingInput as exc:
        print(f"\n!! 规划图触发 interrupt（等待确认）：{json.dumps(exc.question, ensure_ascii=False)[:800]}", flush=True)
        print("演示流程在此停止（该 interrupt 属正常交互，需要前端确认后 resume）。", flush=True)
        raise
    plan_elapsed = round(time.monotonic() - T0, 2)
    print(f"\n规划总耗时：{plan_elapsed}s", flush=True)
    print_plan(plan, "规划结果")

    print("\n== 阶段二：修订指令（重排第二天）==", flush=True)
    instruction = "把第二天的行程重新安排一下，想要更休闲的海滨路线，节奏别太赶"
    plan_start = plan_elapsed
    revised = run_revision_graph(request, plan, instruction, callback("revise"))
    revise_elapsed = round(time.monotonic() - T0 - plan_start, 2)
    print(f"\n修订总耗时：{revise_elapsed}s", flush=True)
    print_plan(revised, "修订结果")

    print("\n===== 阶段耗时时间线（相对起点秒）=====")
    for s in STAGES:
        print(f"  [{s['source']}] {s['status']}: {s['seconds']}s")
    print(f"  规划合计: {plan_elapsed}s | 修订合计: {revise_elapsed}s")

    report = {
        "request": request.model_dump(mode="json"),
        "instruction": instruction,
        "plan_elapsed_s": plan_elapsed,
        "revise_elapsed_s": revise_elapsed,
        "stages": STAGES,
        "events": EVENTS,
        "plan": json.loads(plan.model_dump_json()),
        "revised": json.loads(revised.model_dump_json()),
    }
    out = Path(__file__).resolve().parent.parent / "evaluation" / "reports" / "live_flow_demo.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完整报告已写入 {out}")


if __name__ == "__main__":
    main()
