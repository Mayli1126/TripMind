"""修订链路评测：指令 -> 解析路由（ops / clarify / out_of_scope / regenerate）。

与 `evaluation/evaluator.py`（计划质量离线评测）互补：
本模块测的是**解析路由的正确性**，需要真实 LLM 调用（解析质量无法离线 mock）。

用法（在 backend 目录、配置好 LLM 环境变量后）：
    python -m evaluation.revision_eval                     # 默认数据集+夹具，带摘要
    python -m evaluation.revision_eval --no-summary        # 摘要降级模式（验证指代类指令退化为反问）
    python -m evaluation.revision_eval --tag baseline      # 报告打标签，存 reports/ 目录

报告 JSON 落盘 evaluation/reports/，供改动前后对比（词表扩容 / regenerate_days / 解析模型升级）。
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from app.graphs.revision_graph import RevisionParseError, parse_instruction
from app.models.schemas import TripPlan
from app.services.patch_service import ensure_stable_ids

from .evaluator import load_jsonl

EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET = EVAL_DIR / "revision_cases.jsonl"
DEFAULT_FIXTURE = EVAL_DIR / "revision_fixture.json"
REPORT_DIR = EVAL_DIR / "reports"

VALID_ROUTES = {"ops", "clarify", "out_of_scope", "regenerate", "composite", "service_failed", "parse_failed"}


def load_fixture(path: Path) -> TripPlan:
    plan = TripPlan.model_validate(json.loads(path.read_text(encoding="utf-8")))
    ensure_stable_ids(plan)
    return plan


def resolve_outcome(plan: TripPlan, instruction: str, context: str) -> dict[str, Any]:
    """调用与线上一致的解析路径，归一化为 {route, ops, explanation, used_fast, detail}。"""
    started = time.monotonic()
    try:
        outcome = parse_instruction(plan, instruction, base_version=1, conversation_context=context)
    except RevisionParseError as exc:
        return {
            "route": exc.kind,
            "ops": [],
            "explanation": "",
            "used_fast": False,
            "detail": str(exc.detail)[:300],
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    if outcome.patch is not None and outcome.regenerate is not None:
        # 复合意图：ops 与 regenerate 同发（先 op 后重排）
        return {
            "route": "composite",
            "ops": [op.op for op in outcome.patch.operations],
            "explanation": outcome.patch.explanation,
            "used_fast": outcome.used_fast,
            "detail": f"regenerate_days={outcome.regenerate.day_indexes}",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    if outcome.regenerate is not None:
        return {
            "route": "regenerate",
            "ops": [],
            "explanation": outcome.regenerate.explanation,
            "used_fast": False,
            "detail": f"regenerate_days={outcome.regenerate.day_indexes} keep={len(outcome.regenerate.keep_stable_ids)}",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    return {
        "route": "ops",
        "ops": [op.op for op in outcome.patch.operations],
        "explanation": outcome.patch.explanation,
        "used_fast": outcome.used_fast,
        "detail": "",
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def grade_case(case: dict[str, Any], outcome: dict[str, Any], no_summary: bool = False) -> dict[str, Any]:
    """按用例预期给单条结果打分，返回逐项判定（不抛异常）。"""
    expected_route = case.get("degraded_route") if (no_summary and case.get("degraded_route")) else case.get("expected_route")
    ops = outcome.get("ops") or []
    checks = {
        "route": outcome.get("route") == expected_route,
        "expected_ops": all(op in ops for op in case.get("expected_ops") or []),
        "expected_ops_any": (not case.get("expected_ops_any")) or any(op in ops for op in case["expected_ops_any"]),
        "forbid_ops": not any(op in ops for op in case.get("forbid_ops") or []),
        "forbid_routes": outcome.get("route") not in (case.get("forbid_routes") or []),
    }
    return {
        "id": case["id"],
        "category": case["category"],
        "instruction": case["instruction"],
        "expected_route": expected_route,
        "got_route": outcome.get("route"),
        "got_ops": ops,
        "explanation": outcome.get("explanation", ""),
        "detail": outcome.get("detail", ""),
        "used_fast": outcome.get("used_fast", False),
        "elapsed_ms": outcome.get("elapsed_ms", 0),
        "checks": checks,
        "passed": all(checks.values()),
    }


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    by_category: dict[str, list[dict[str, Any]]] = {}
    for item in results:
        by_category.setdefault(item["category"], []).append(item)
    summary = {
        "total": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "pass_rate": round(sum(1 for r in results if r["passed"]) / len(results), 4) if results else 0,
        "categories": {
            category: {
                "total": len(items),
                "passed": sum(1 for r in items if r["passed"]),
            }
            for category, items in sorted(by_category.items())
        },
        "fast_path_hits": sum(1 for r in results if r["used_fast"]),
        "avg_elapsed_ms": round(sum(r["elapsed_ms"] for r in results) / len(results)) if results else 0,
    }
    return summary


def run_eval(dataset_path: Path, fixture_path: Path, no_summary: bool = False) -> dict[str, Any]:
    cases = load_jsonl(dataset_path)
    plan = load_fixture(fixture_path)
    results = []
    for case in cases:
        context = "" if no_summary else (case.get("summary_context") or "")
        outcome = resolve_outcome(plan, case["instruction"], context)
        results.append(grade_case(case, outcome, no_summary=no_summary))
    summary = aggregate(results)
    return {"summary": summary, "results": results}


def print_report(report: dict[str, Any]) -> None:
    summary = report["summary"]
    print(f"\n总计 {summary['total']} 条，通过 {summary['passed']}（{summary['pass_rate']:.0%}），"
          f"fast快路 {summary['fast_path_hits']} 次，平均 {summary['avg_elapsed_ms']}ms\n")
    for category, stat in summary["categories"].items():
        mark = "✓" if stat["passed"] == stat["total"] else "✗"
        print(f"  {mark} {category:<18} {stat['passed']}/{stat['total']}")
    failures = [r for r in report["results"] if not r["passed"]]
    if failures:
        print(f"\n失败明细（{len(failures)} 条）：")
        for r in failures:
            print(f"  [{r['id']}] 预期 {r['expected_route']} 实得 {r['got_route']} ops={r['got_ops']}")
            print(f"        指令：{r['instruction']}")
            if r["detail"]:
                print(f"        细节：{r['detail']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="修订链路解析评测（需真实 LLM）")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--no-summary", action="store_true", help="不喂会话摘要，验证指代类指令退化为反问")
    parser.add_argument("--tag", default="", help="报告文件名标签，如 baseline / after-vocab")
    parser.add_argument("--output", type=Path, help="报告输出路径（默认 reports/ 下按时间戳生成）")
    args = parser.parse_args()

    report = run_eval(args.dataset, args.fixture, no_summary=args.no_summary)
    print_report(report)

    REPORT_DIR.mkdir(exist_ok=True)
    output = args.output or (REPORT_DIR / f"revision_eval_{args.tag or 'run'}_{time.strftime('%Y%m%d_%H%M%S')}.json")
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n报告已写入 {output}")


if __name__ == "__main__":
    main()
