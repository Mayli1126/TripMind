"""按账号隔离的对话快照与用户显式偏好记忆。"""
from ..infrastructure.database import application_database


def initialize():
    with application_database.connection() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS conversations (
          id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL,
          trip_id TEXT, title TEXT NOT NULL, snapshot TEXT NOT NULL,
          revision INTEGER NOT NULL DEFAULT 1, updated_at INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_conversation_user ON conversations(user_id, updated_at);
        CREATE TABLE IF NOT EXISTS preference_memories (
          id TEXT PRIMARY KEY, user_id TEXT NOT NULL, content TEXT NOT NULL,
          city TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
          updated_at INTEGER NOT NULL);
        ''')
        db.execute('BEGIN IMMEDIATE')
        columns = {r['name'] for r in db.execute('PRAGMA table_info(preference_memories)')}
        for name, declaration in {
            'category': "TEXT NOT NULL DEFAULT 'general'",
            'value': "TEXT NOT NULL DEFAULT ''",
            'polarity': "TEXT NOT NULL DEFAULT 'prefer'",
            'expires_at': 'INTEGER',
            'revision': 'INTEGER NOT NULL DEFAULT 0',
        }.items():
            if name not in columns:
                db.execute(f'ALTER TABLE preference_memories ADD COLUMN {name} {declaration}')
        db.execute('''CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
            prefix_hash TEXT NOT NULL, processed_count INTEGER NOT NULL,
            summary_json TEXT NOT NULL, updated_at INTEGER NOT NULL)''')


def memories(user_id):
    with application_database.connection() as db:
        return [dict(row) for row in db.execute('SELECT * FROM preference_memories WHERE user_id=? ORDER BY updated_at DESC', (user_id,))]


def memory_context(user_id, city=''):
    from .preference_memory_service import effective_memories, render_memory
    rows = effective_memories(memories(user_id), city)
    rows.sort(key=lambda r: (bool(r['city']), r['updated_at'], r['id']), reverse=True)
    return '\n'.join(render_memory(r) for r in rows[:8])[:1600]


_LAYER_LABELS = {"semantic": "画像", "episodic": "经历", "procedural": "倾向"}
_LAYER_WEIGHTS = {"semantic": 1.2, "episodic": 1.0, "procedural": 0.8}
_CONTEXT_CAP = 1600


def _cjk_bigrams(text):
    """轻量词元：中文相邻两字（携带组合语义）+ 单字（容错同义换字）+ 英文整词。"""
    import re
    terms = set()
    for word in re.findall(r"[a-zA-Z0-9]+", text):
        terms.add(word.casefold())
    clean = "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff")
    terms.update(clean)
    terms.update(a + b for a, b in zip(clean, clean[1:]))
    return terms


def _recall_score(entry, instruction_terms):
    """BM25-lite：bigram 双倍权重 + unigram 兜底的覆盖率 × 置信度 × 层权重 × 城市加权。

    bigram 捕捉组合语义（"海鲜"），unigram 容忍同义换字（"海滨"↔"海边"共享"海"）。
    """
    content_terms = _cjk_bigrams(entry["content"])
    if not content_terms or not instruction_terms:
        return 0.0
    bigrams = {t for t in content_terms if len(t) == 2}
    unigrams = {t for t in content_terms if len(t) == 1}
    hits_bi = sum(2 for t in bigrams if t in instruction_terms)
    hits_uni = sum(1 for t in unigrams if t in instruction_terms)
    denominator = 2 * len(bigrams) + len(unigrams)
    coverage = (hits_bi + hits_uni) / denominator if denominator else 0.0
    if coverage <= 0:
        return 0.0
    score = coverage * float(entry.get("confidence", 0.5)) * _LAYER_WEIGHTS.get(entry["layer"], 1.0)
    if entry.get("city"):
        score *= 1.3  # 城市专属记忆与本次目的地相关时优先
    return score


def layered_context(user_id, city='', instruction='', embedder=None):
    """分层记忆组装（阶段四 4c/4d 增补）：显式偏好优先 + 推断记忆语义召回。

    返回注入 TripRequest.memory_context 的文本；总长 1600 字上限。
    召回优先级：显式 embedder 参数 > 本地 BGE（fastembed，读 stored 向量）
    > 纯关键词。语义模式下关键词与相似度五五融合，门槛 0.3。
    """
    from .preference_memory_service import effective_memories, render_memory
    from .memory_store import entries as inferred_entries

    explicit = memory_context(user_id, city)
    parts = [line for line in explicit.split("\n") if line]
    remaining = _CONTEXT_CAP - len("\n".join(parts))
    if remaining > 80:
        instruction_terms = _cjk_bigrams(instruction or "")
        # 默认语义通道：本地 BGE 可用时算一次指令向量，条目向量读落库存的
        semantic_service = None
        instruction_vec = None
        if embedder is None and instruction.strip():
            from . import memory_embedding_service
            if memory_embedding_service.available():
                instruction_vec = memory_embedding_service.embed(instruction)
                if instruction_vec:
                    semantic_service = memory_embedding_service
        scored = []
        try:
            candidates = inferred_entries(user_id)
        except Exception:  # 旧库缺 memory_entries 表：只降级到显式偏好，不影响规划
            candidates = []
        for entry in candidates:
            if entry["city"] and city and _norm_city(entry["city"]) != _norm_city(city):
                continue  # 城市专属记忆与本次目的地无关，不注入
            keyword_score = _recall_score(entry, instruction_terms)
            if embedder is not None or semantic_service is not None:
                if embedder is not None:
                    sem_score = max(0.0, float(embedder(entry["content"])))
                else:
                    entry_vec = _entry_vector(entry, semantic_service)
                    sem_score = semantic_service.cosine(entry_vec, instruction_vec) if entry_vec else 0.0
                # 语义主导融合（0.4 关键词 + 0.6 相似度）：语义召回的存在意义
                # 就是换说法也能命中，门槛须容忍纯语义命中（实测合法换说法
                # ~0.28-0.45，无关对 ~0.24 以下，0.25 居中）
                score = 0.4 * keyword_score + 0.6 * sem_score
                if score < 0.25:
                    continue
            else:
                score = keyword_score
                if score < 0.03:  # 纯关键词模式下的噪声门槛
                    continue
            scored.append((score, entry))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        label = _LAYER_LABELS.get
        lines = []
        for score, entry in scored[:6]:
            city_tag = f"（{entry['city']}）" if entry.get("city") else ""
            if entry["layer"] == "semantic":
                # 引述式注入：记忆是历史言行记录而非画像断言，泛化判断留给推理模型
                lines.append(f"[偏好记录]曾表示：{entry['content']}{city_tag}")
            else:
                lines.append(f"[{label(entry['layer'], '参考')}]{entry['content']}{city_tag}")
        recall_text = "\n".join(lines)[:remaining]
        if recall_text:
            parts.append(recall_text)
    return "\n".join(parts)[:_CONTEXT_CAP]


def _entry_vector(entry, semantic_service):
    """条目向量：优先读落库存的（蒸馏时算好），缺失时现算一条。"""
    import json
    stored = entry.get("embedding_json")
    if stored:
        try:
            return json.loads(stored)
        except (ValueError, TypeError):
            pass
    return semantic_service.embed(entry["content"])


def _norm_city(city):
    from .preference_memory_service import normalize_city
    return normalize_city(city)
