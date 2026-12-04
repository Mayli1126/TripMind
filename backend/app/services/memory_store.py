"""分层长期记忆存储：语义/情景/程序三层推断记忆的读写与生命周期。

与显式偏好（preference_memories）分离存储、读取时统一合并（layered_context）。
推断记忆一律 source='inferred'：自动写入、用户可见可随时删除。
冲突铁律：推断记忆永不覆盖显式偏好（写入时与显式冲突的内容直接丢弃）。
"""
from __future__ import annotations

import secrets
import time
import unicodedata

from ..infrastructure.database import application_database

LAYERS = ("semantic", "episodic", "procedural")
MAX_CONTENT_CHARS = 400
MAX_ENTRIES_PER_USER = 50


def _normalize(content: str) -> str:
    """内容归一化：去空白差异与全半角差异，用于去重判定。"""
    return "".join(unicodedata.normalize("NFKC", content).split()).casefold()


def initialize():
    with application_database.connection() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS memory_entries (
          id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
          layer TEXT NOT NULL, content TEXT NOT NULL,
          source TEXT NOT NULL DEFAULT 'inferred',
          confidence REAL NOT NULL DEFAULT 0.5,
          city TEXT NOT NULL DEFAULT '', trip_id TEXT,
          enabled INTEGER NOT NULL DEFAULT 1,
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
          expires_at INTEGER);
        CREATE INDEX IF NOT EXISTS idx_memory_user_layer
          ON memory_entries(user_id, layer, enabled);
        ''')
        columns = {r['name'] for r in db.execute('PRAGMA table_info(memory_entries)')}
        if 'embedding_json' not in columns:
            db.execute('ALTER TABLE memory_entries ADD COLUMN embedding_json TEXT')
        if 'evidence' not in columns:
            db.execute("ALTER TABLE memory_entries ADD COLUMN evidence TEXT NOT NULL DEFAULT ''")
        # 程序记忆（4d）：编辑行为计数器——同类动作跨版本出现才升格为倾向
        db.execute('''
        CREATE TABLE IF NOT EXISTS memory_action_stats (
          user_id TEXT NOT NULL, action_key TEXT NOT NULL,
          count INTEGER NOT NULL DEFAULT 0,
          examples TEXT NOT NULL DEFAULT '[]',
          updated_at INTEGER NOT NULL,
          PRIMARY KEY (user_id, action_key));''')


def _embed_json(content: str) -> str | None:
    """落库时计算内容向量（best-effort；不可用时存 NULL，读取侧自动降级关键词）。"""
    from . import memory_embedding_service
    vector = memory_embedding_service.embed(content)
    import json as _json
    return _json.dumps(vector) if vector else None


def _row_to_dict(row) -> dict:
    row = dict(row)
    row["enabled"] = bool(row["enabled"])
    return row


def add_entry(user_id: str, layer: str, content: str, *, confidence: float = 0.5,
              city: str = "", trip_id: str | None = None,
              expires_at: int | None = None, source: str = "inferred",
              evidence: str = "") -> dict:
    """写入一条记忆；内容去重（同层同归一化文本）时更新原条目而非重复插入。

    超出每用户上限时淘汰置信度最低、最旧的条目。
    """
    if layer not in LAYERS:
        raise ValueError(f"未知记忆层: {layer}，应为 {LAYERS} 之一")
    content = content.strip()[:MAX_CONTENT_CHARS]
    if not content:
        raise ValueError("记忆内容不能为空")
    if not 0 <= confidence <= 1:
        raise ValueError("置信度必须在 0-1 之间")
    # 置信度策略（宁窄勿宽）：语义记忆是单次表达的推断，首录最多 0.6——
    # 单次"别排博物馆"不配写成长期画像；同类表达再次出现时升格到 0.85+。
    # 情景记忆除外：它来自用户亲口确认的成行事实，无需升格机制。
    if source == "inferred" and layer == "semantic":
        confidence = min(confidence, 0.6)
    evidence = (evidence or "").strip()[:80]
    now = int(time.time())
    normalized = _normalize(content)
    with application_database.connection() as db:
        existing = db.execute(
            "SELECT * FROM memory_entries WHERE user_id=? AND layer=? AND enabled=1",
            (user_id, layer)).fetchall()
        for row in existing:
            if _normalize(row["content"]) == normalized:
                # 同内容再次出现 = 证据重复，语义记忆升格到 0.85+（画像才配得上）
                bumped = max(confidence, 0.85) if layer == "semantic" else max(confidence, 0.8)
                db.execute(
                    "UPDATE memory_entries SET confidence=MAX(confidence, ?), "
                    "updated_at=?, expires_at=COALESCE(?, expires_at), "
                    "embedding_json=COALESCE(?, embedding_json), "
                    "evidence=COALESCE(NULLIF(?, ''), evidence) WHERE id=?",
                    (bumped, now, expires_at, _embed_json(content), evidence, row["id"]))
                return _row_to_dict(db.execute(
                    "SELECT * FROM memory_entries WHERE id=?", (row["id"],)).fetchone())
        # 上限治理：超限时淘汰置信度最低、最旧的条目
        count = db.execute(
            "SELECT COUNT(*) AS n FROM memory_entries WHERE user_id=? AND enabled=1",
            (user_id,)).fetchone()["n"]
        if count >= MAX_ENTRIES_PER_USER:
            victim = db.execute(
                "SELECT id FROM memory_entries WHERE user_id=? AND enabled=1 "
                "ORDER BY confidence ASC, updated_at ASC LIMIT 1",
                (user_id,)).fetchone()
            if victim:
                db.execute("DELETE FROM memory_entries WHERE id=?", (victim["id"],))
        entry_id = secrets.token_hex(12)
        db.execute(
            "INSERT INTO memory_entries (id, user_id, layer, content, source, confidence, "
            "city, trip_id, enabled, created_at, updated_at, expires_at, embedding_json, evidence) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            (entry_id, user_id, layer, content, source, confidence,
             city.strip().removesuffix("市"), trip_id, now, now, expires_at,
             _embed_json(content), evidence))
        return _row_to_dict(db.execute(
            "SELECT * FROM memory_entries WHERE id=?", (entry_id,)).fetchone())


def _active(row: dict) -> bool:
    return row["enabled"] and (row["expires_at"] is None or row["expires_at"] > time.time())


def entries(user_id: str, layer: str | None = None) -> list[dict]:
    """列出用户的活跃记忆；可按层过滤，最新更新在前。"""
    sql = "SELECT * FROM memory_entries WHERE user_id=? AND enabled=1"
    params: list = [user_id]
    if layer:
        if layer not in LAYERS:
            raise ValueError(f"未知记忆层: {layer}")
        sql += " AND layer=?"
        params.append(layer)
    sql += " ORDER BY updated_at DESC"
    with application_database.connection() as db:
        rows = [_row_to_dict(r) for r in db.execute(sql, tuple(params))]
    return [r for r in rows if _active(r)]


def entries_by_layer(user_id: str) -> dict[str, list[dict]]:
    """按层分组的透明度视图（GET /library/memories/layers 的数据源）。"""
    grouped: dict[str, list[dict]] = {layer: [] for layer in LAYERS}
    for row in entries(user_id):
        row.pop("embedding_json", None)  # 向量数组不外泄给前端
        grouped[row["layer"]].append(row)
    return grouped


def delete_entry(user_id: str, entry_id: str) -> bool:
    """硬删除一条记忆；只能删自己的（user_id 校验内置于 WHERE）。"""
    with application_database.connection() as db:
        cursor = db.execute(
            "DELETE FROM memory_entries WHERE id=? AND user_id=?", (entry_id, user_id))
        return cursor.rowcount > 0


# ---- 程序记忆（4d）：编辑行为计数 ----

ACTION_PROMOTIONS = {
    # action_key 前缀 → 人类可读模板（{category} 占位）
    "del": "多次修订中删除「{category}」类景点",
    "density:reduce": "倾向压缩单日安排密度",
    "density:increase": "倾向加大单日安排密度",
    "budget:reduce": "倾向下调行程预算",
    "budget:increase": "倾向上调行程预算",
}


def bump_action(user_id: str, action_key: str, example: str) -> int:
    """累计一次编辑动作；返回当前次数。examples 只留最近 5 条证据。"""
    import json as _json
    now = int(time.time())
    with application_database.connection() as db:
        row = db.execute(
            "SELECT count, examples FROM memory_action_stats WHERE user_id=? AND action_key=?",
            (user_id, action_key)).fetchone()
        if row:
            count = row["count"] + 1
            examples = _json.loads(row["examples"])
        else:
            count, examples = 1, []
        examples.append(example)
        db.execute(
            "INSERT INTO memory_action_stats (user_id, action_key, count, examples, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, action_key) DO UPDATE SET "
            "count=excluded.count, examples=excluded.examples, updated_at=excluded.updated_at",
            (user_id, action_key, count, _json.dumps(examples[-5:], ensure_ascii=False), now))
    return count


def action_stats(user_id: str) -> list[dict]:
    with application_database.connection() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM memory_action_stats WHERE user_id=? AND count>=? ORDER BY count DESC",
            (user_id, 2))]
