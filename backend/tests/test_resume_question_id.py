"""确认卡片编号回归：用户回答必须对上"当前这张卡片"。

背景：RedisSaver 恢复时读不到 task.interrupts，图里那段 expected_question
对账在 Redis 路径上失效。改成在任务记录里存 question_id，恢复时比对，
不依赖 saver 的能力。
"""
import json
import time
from unittest import TestCase

import fakeredis
from fastapi import HTTPException

from app.infrastructure import redis_client
from app.services.job_admission import ADMISSION_KEY


class ResumeQuestionIdTests(TestCase):
    def setUp(self):
        self._orig_client = redis_client._client
        redis_client._client = fakeredis.FakeRedis(decode_responses=True)
        redis_client._group_ready = False

    def tearDown(self):
        redis_client._client = self._orig_client
        redis_client._group_ready = False

    def _seed(self, job_id, question_id):
        client = redis_client._client
        waiting = {
            "type": "budget_confirm",
            "question": "是否降级住宿？",
            "options": [{"value": "downgrade", "label": "降级"}, {"value": "keep", "label": "保留"}],
        }
        if question_id:
            waiting["question_id"] = question_id
        client.hset(f"trip:job:{job_id}", mapping={
            "status": "waiting_input",
            "waiting_input": json.dumps(waiting, ensure_ascii=False),
            "request": json.dumps({"city": "北京", "travel_days": 1}, ensure_ascii=False),
            "metrics": "{}",
            "admission_until": str(time.time() + 600),
        })
        client.hset(ADMISSION_KEY, job_id, "1")

    def _stream_types(self):
        entries = redis_client._client.xrange(redis_client._STREAM)
        return [fields.get("type") for _id, fields in entries]

    def test_stale_question_id_is_rejected_and_job_stays_waiting(self):
        self._seed("job-q", question_id="Q2")
        with self.assertRaises(HTTPException) as ctx:
            redis_client.resume_job("job-q", "downgrade", "Q1")
        self.assertEqual(ctx.exception.status_code, 409)
        state = redis_client._client.hgetall("trip:job:job-q")
        self.assertEqual(state["status"], "waiting_input")
        self.assertEqual(self._stream_types(), [])

    def test_matching_question_id_enqueues_resume(self):
        self._seed("job-q", question_id="Q2")
        self.assertTrue(redis_client.resume_job("job-q", "keep", "Q2"))
        self.assertEqual(self._stream_types(), ["resume"])
        self.assertEqual(redis_client._client.hget("trip:job:job-q", "status"), "queued")

    def test_missing_question_id_keeps_old_clients_working(self):
        # 老前端不带编号：放行，行为与改造前一致
        self._seed("job-q", question_id="Q2")
        self.assertTrue(redis_client.resume_job("job-q", "keep"))

    def test_legacy_job_without_question_id_accepts_any_answer(self):
        self._seed("job-q", question_id=None)
        self.assertTrue(redis_client.resume_job("job-q", "keep", "whatever"))
