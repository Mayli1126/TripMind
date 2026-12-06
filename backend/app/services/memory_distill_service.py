"""记忆蒸馏服务：从用户拍板的事件中抽取分层长期记忆（best-effort，失败静默）。

事件源（铁律：没有用户拍板就没有蒸馏）：
- 拍板落地（commit）→ 语义蒸馏：拍板前的规划与修订语言是可靠偏好证据
- 成行回访（feedback: went=True）→ 情景蒸馏：用户亲口确认"去过"，绝不虚构经历

写入经 memory_store.add_entry（去重/上限/淘汰兜底）；与显式偏好冲突的内容
被双层过滤：prompt 明令 + 代码归一化匹配。任何失败只记日志，不阻断主链路。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata

from ..infrastructure.llm_client import LLMClient
from ..infrastructure.structured_output import invoke_structured
from . import memory_store
from .conversation_store import memories as explicit_memories
from .preference_memory_service import normalize as normalize_text

logger = logging.getLogger("tripmind.memory_distill")

MAX_ENTRIES_PER_DISTILL = 5
MAX_EPISODIC_AGE_DAYS = 90

# 蒸馏输出的契约：数组、固定字段。约束解码后这里不再需要"从文本里捞数组"。
_DISTILL_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "layer": {"type": "string", "enum": ["semantic", "episodic", "procedural"]},
            "content": {"type": "string"},
            "confidence": {"type": "number"},
            "city": {"type": "string"},
            "evidence": {"type": "string"},
        },
        "required": ["layer", "content", "confidence", "city", "evidence"],
    },
}

_llm: LLMClient | None = None
_llm_failed = False
_llm_lock = threading.Lock()


def _get_distill_llm() -> LLMClient | None:
    """惰性单例；未配置 API Key 时返回 None 并永久标记失败（蒸馏静默停用）。"""
    global _llm, _llm_failed
    if _llm is None and not _llm_failed:
        with _llm_lock:
            if _llm is None and not _llm_failed:
                try:
                    candidate = LLMClient(temperature=0.2, max_tokens=1200, purpose="distill")
                except Exception as exc:
                    logger.info("记忆蒸馏不可用（LLM 初始化失败）：%s", type(exc).__name__)
                    _llm_failed = True
                else:
                    if not candidate.api_key:
                        logger.info("记忆蒸馏不可用（未配置 LLM_API_KEY）")
                        _llm_failed = True
                    else:
                        _llm = candidate
    return _llm


def _explicit_contents(user_id: str) -> list[str]:
    return [row["content"] for row in explicit_memories(user_id)]


def _conflicts_with_explicit(content: str, explicit: list[str]) -> bool:
    """代码层冲突过滤：归一化后与任一显式偏好相同或互为包含 → 视为冲突丢弃。"""
    normalized = normalize_text(content)
    if not normalized:
        return True
    for pref in explicit:
        pref_norm = normalize_text(pref)
        if not pref_norm:
            continue
        if normalized == pref_norm or normalized in pref_norm or pref_norm in normalized:
            return True
    return False


def _parse_entries(raw: str, allowed_layers: tuple[str, ...]) -> list[dict]:
    """解析模型输出：宽松提取 JSON 数组，逐条校验钳制；畸形输入返回空表。"""
    match = re.search(r"\[.*\]", raw, re.DOTALL)
    if not match:
        return []
    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    parsed = []
    for item in items[:MAX_ENTRIES_PER_DISTILL]:
        if not isinstance(item, dict):
            continue
        layer = item.get("layer")
        content = str(item.get("content") or "").strip()
        if layer not in allowed_layers or not content:
            continue
        try:
            confidence = min(1.0, max(0.0, float(item.get("confidence", 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        parsed.append({"layer": layer, "content": content[:200],
                       "confidence": confidence,
                       "city": str(item.get("city") or "").strip()[:50],
                       "evidence": str(item.get("evidence") or "").strip()[:80]})
    return parsed


def _semantic_material(request, plan) -> dict:
    """语义蒸馏的资料：拍板前的需求表达 + 成行计划摘要（不含逐时刻安排）。"""
    return {
        "city": plan.city,
        "dates": f"{plan.start_date} ~ {plan.end_date}",
        "user_stated": request.free_text_input or "",
        "preferences_selected": request.preferences or [],
        "pace": request.pace,
        "budget_limit": request.budget_limit,
        "accommodation": request.accommodation,
        "plan_themes": [d.theme or d.description for d in plan.days],
    }


def _episodic_material(request, plan, visited_items: list[str], feedback_note: str) -> dict:
    """情景蒸馏的资料：确认成行的行程事实（打卡条目 = 用户实地到访的地点）。"""
    return {
        "city": plan.city,
        "dates": f"{plan.start_date} ~ {plan.end_date}",
        "trip_themes": [d.theme or d.description for d in plan.days],
        "visited_places": visited_items[:30],
        "user_feedback_note": feedback_note or "",
        "user_stated": request.free_text_input or "",
    }


def _run_distill(user_id: str, material: dict, explicit: list[str], layer_hint: str,
                 *, trip_id: str | None = None, expire_days: int | None = None) -> list[dict]:
    """共同执行体：组装 → 调用 → 解析 → 冲突过滤 → 落库。"""
    llm = _get_distill_llm()
    if llm is None:
        return []
    from ..harness.context import ContextBuilder
    messages = ContextBuilder().build_memory_distill_messages(material, explicit, layer_hint)
    raw = invoke_structured(llm, messages, schema=_DISTILL_SCHEMA,
                            name="memory_distill", mode="text", max_tokens=1200).content
    entries = _parse_entries(raw, allowed_layers=(layer_hint,))
    written = []
    for entry in entries:
        if _conflicts_with_explicit(entry["content"], explicit):
            continue
        expires_at = (int(time.time()) + expire_days * 86400) if expire_days else None
        written.append(memory_store.add_entry(
            user_id, entry["layer"], entry["content"],
            confidence=entry["confidence"], city=entry["city"] or material.get("city", ""),
            trip_id=trip_id, expires_at=expires_at, evidence=entry["evidence"]))
    return written


def distill_semantic(user_id: str, request, plan, *, llm=None) -> list[dict]:
    """拍板落地事件：从需求表达与计划主题抽语义记忆。llm 参数供测试注入。"""
    explicit = _explicit_contents(user_id)
    material = _semantic_material(request, plan)
    return _run(user_id, material, explicit, "semantic", llm=llm)


def distill_episodic(user_id: str, request, plan, visited_items: list[str],
                     feedback_note: str = "", *, trip_id: str | None = None,
                     llm=None) -> list[dict]:
    """成行回访事件：从确认成行的行程事实抽情景记忆，带 trip 指针与 90 天时效。"""
    explicit = _explicit_contents(user_id)
    material = _episodic_material(request, plan, visited_items, feedback_note)
    return _run(user_id, material, explicit, "episodic", llm=llm,
                trip_id=trip_id, expire_days=MAX_EPISODIC_AGE_DAYS)


def _run(user_id: str, material: dict, explicit: list[str], layer_hint: str,
         *, llm=None, trip_id: str | None = None, expire_days: int | None = None) -> list[dict]:
    if llm is not None:  # 测试注入
        global _llm
        saved, _llm = _llm, llm
        try:
            return _run_distill(user_id, material, explicit, layer_hint,
                                trip_id=trip_id, expire_days=expire_days)
        finally:
            _llm = saved
    if _get_distill_llm() is None:
        return []  # LLM 未配置：静默跳过
    try:
        return _run_distill(user_id, material, explicit, layer_hint,
                            trip_id=trip_id, expire_days=expire_days)
    except Exception:
        logger.exception("记忆蒸馏失败（已静默）")
        return []


def schedule_distill(func, *args) -> None:
    """后台 daemon 线程执行蒸馏；绝不阻塞、绝不抛出。"""
    def _worker():
        try:
            func(*args)
        except Exception:
            logger.exception("后台记忆蒸馏失败（已静默）")
    threading.Thread(target=_worker, daemon=True, name="memory-distill").start()


# ---- 程序记忆（4d）：从版本链 diff 统计编辑倾向 ----

def _extract_actions(plan_a, plan_b, change_note: str) -> list[tuple[str, str]]:
    """对比相邻两版计划，提取 [(action_key, 证据)]。

    v1 只统计类别级动作：删除类目、单日密度变化（±2 以上）、预算增减。
    """
    actions = []
    names_b = {a.name for d in plan_b.days for a in d.attractions}
    for day in plan_a.days:
        for attraction in day.attractions:
            if attraction.name not in names_b:
                category = attraction.category or "景点"
                actions.append((f"del:{category}",
                                f"删除「{attraction.name}」（{category}）"))
    places_a = sum(len(d.attractions) for d in plan_a.days)
    places_b = sum(len(d.attractions) for d in plan_b.days)
    note = f"（{change_note[:30]}）" if change_note else ""
    if places_a - places_b >= 2:
        actions.append(("density:reduce", f"单日地点总数 {places_a}→{places_b}{note}"))
    elif places_b - places_a >= 2:
        actions.append(("density:increase", f"单日地点总数 {places_a}→{places_b}{note}"))
    budget_a = plan_a.budget.total if plan_a.budget else None
    budget_b = plan_b.budget.total if plan_b.budget else None
    if budget_a and budget_b and budget_b < budget_a:
        actions.append(("budget:reduce", f"预算 {budget_a}→{budget_b}"))
    elif budget_a and budget_b and budget_b > budget_a:
        actions.append(("budget:increase", f"预算 {budget_a}→{budget_b}"))
    return actions


def _procedural_content(action_key: str) -> str:
    from . import memory_store
    if ":" in action_key and action_key.startswith("del:"):
        return memory_store.ACTION_PROMOTIONS["del"].format(category=action_key.split(":", 1)[1])
    return memory_store.ACTION_PROMOTIONS.get(action_key, f"编辑行为模式：{action_key}")


def harvest_procedural(user_id: str, trip_id: str, *, store=None) -> list[dict]:
    """成行确认事件：收割该行程全部版本 diff 的编辑行为，升格为倾向记忆。

    升格铁律与蒸馏同源：同类动作跨版本出现 ≥2 次才写（单次不写，
    防一次偶然污染）；evidence 带最近的具体例子。
    """
    store = store or _default_trip_store()
    versions = store.iter_version_plans(trip_id)
    written = []
    for (_, plan_a, note_a), (_, plan_b, _) in zip(versions, versions[1:]):
        # 升格按"跨版本出现的 diff 次数"计：同一次修订删多个同类景点只算一次
        # （一次删俩博物馆是同一个意图，不是两份证据）
        pair_actions: dict[str, list[str]] = {}
        for action_key, example in _extract_actions(plan_a, plan_b, note_a):
            pair_actions.setdefault(action_key, []).append(example)
        for action_key, examples in pair_actions.items():
            count = memory_store.bump_action(user_id, action_key, "；".join(examples))
            if count < 2:
                continue  # 单次不写
            stats = {s["action_key"]: s for s in memory_store.action_stats(user_id)}
            stored_examples = json.loads(stats.get(action_key, {}).get("examples", "[]"))
            content = _procedural_content(action_key)
            written.append(memory_store.add_entry(
                user_id, "procedural", content,
                confidence=min(0.9, 0.5 + 0.15 * count),
                evidence="；".join(stored_examples[-3:])))
    # 同一动作可能反复写同一条目——add_entry 去重会合并，返回去重后的实际条目
    seen, unique = set(), []
    for row in written:
        if row["id"] not in seen:
            seen.add(row["id"])
            unique.append(row)
    return unique


def _default_trip_store():
    from .trip_store_service import trip_store_service
    return trip_store_service
