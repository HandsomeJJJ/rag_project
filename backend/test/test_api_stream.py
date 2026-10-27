"""SSE 流式与访问控制的离线测试。

用假的链对象替换 `app.state.rag_service`，因此不需要 API Key、向量库调用或 MCP。
会话目录指向临时目录，避免污染仓库里的 `chat_history/`。
"""

import json
import os
import sys
import tempfile
import unittest
from typing import Any

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from fastapi.testclient import TestClient

import api.main as api_main
from core import config


class FakeChain:
    def __init__(self, deltas):
        self.deltas = deltas

    async def astream(self, value: dict[str, Any], config_: dict[str, Any]):
        sink = value.get("sources_sink")
        metrics = value.get("metrics_sink")
        for delta in self.deltas:
            yield delta
        if isinstance(sink, list):
            sink.append({"cited": [{"article": "第五十八条", "source": "Labor_Law.txt"}], "references": []})
        if isinstance(metrics, dict):
            metrics.update({"evidence_chunks": 6, "tool_rounds": 0, "rewritten": False})


class FakeRagService:
    def __init__(self, deltas):
        self.chain = FakeChain(deltas)

    def shutdown(self):
        pass


class TempHistoryMixin:
    def start_temp_history(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._backup_dir = config.chat_history_directory
        config.chat_history_directory = self._tmp.name
        self.addCleanup(self._restore)

    def _restore(self):
        config.chat_history_directory = self._backup_dir
        self._tmp.cleanup()


class TestChatStream(TempHistoryMixin, unittest.TestCase):
    def setUp(self):
        self.start_temp_history()
        # 不进入 with 语句就不会触发 lifespan，也就不会构造真实的 RagService。
        self.client = TestClient(api_main.app)
        api_main.app.state.rag_service = FakeRagService(
            ["### ⚖️ 初步判定\n", "依据", "第五十八条", "，应当支付经济补偿。"]
        )
        os.environ.pop("API_AUTH_TOKEN", None)

    def test_streams_many_small_frames_not_one_blob(self):
        response = self.client.post("/chat", json={"question": "试用期被辞退有补偿吗"})
        self.assertEqual(response.status_code, 200)
        body = response.text

        content_frames = [
            block for block in body.split("\n\n")
            if block.startswith("data: ") and "content" in block
        ]
        self.assertGreaterEqual(len(content_frames), 4, "每个模型增量应对应一个 SSE 帧")
        joined = "".join(
            json.loads(block[len("data: "):])["content"] for block in content_frames
        )
        self.assertIn("第五十八条", joined)
        self.assertNotIn("\n\n\n", body, "不应产生空帧")

    def test_emits_sources_trace_and_done_events(self):
        body = self.client.post("/chat", json={"question": "有补偿吗"}).text
        self.assertIn("event: session", body)
        self.assertIn("event: sources", body)
        self.assertIn("event: trace", body)
        self.assertIn("event: done", body)

        trace_block = next(b for b in body.split("\n\n") if b.startswith("event: trace"))
        metrics = json.loads(trace_block.split("data: ", 1)[1])
        self.assertEqual(metrics["evidence_chunks"], 6)
        self.assertGreaterEqual(metrics["answer_chars"], 1)
        self.assertFalse(metrics["aborted"])

    def test_new_session_id_is_returned_before_content(self):
        body = self.client.post("/chat", json={"question": "新问题"}).text
        blocks = [b for b in body.split("\n\n") if b]
        self.assertTrue(blocks[0].startswith("event: session"))
        session_id = json.loads(blocks[0].split("data: ", 1)[1])["session_id"]
        self.assertRegex(session_id, r"^chat_[a-f0-9]{12}$")

    def test_rejects_invalid_session_id(self):
        response = self.client.post(
            "/chat", json={"question": "x", "session_id": "chat_../../etc/passwd"}
        )
        self.assertEqual(response.status_code, 422)

    def test_regenerate_on_missing_session_is_404(self):
        response = self.client.post(
            "/chat",
            json={"question": "x", "session_id": "chat_doesnotexist0", "regenerate_message_index": 0},
        )
        self.assertEqual(response.status_code, 404)


class TestAccessControl(TempHistoryMixin, unittest.TestCase):
    def setUp(self):
        self.start_temp_history()
        self.client = TestClient(api_main.app)
        api_main.app.state.rag_service = FakeRagService(["答复"])

    def tearDown(self):
        os.environ.pop("API_AUTH_TOKEN", None)

    def test_no_auth_required_when_token_unset(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/sessions").status_code, 200)

    def test_token_required_when_configured(self):
        os.environ["API_AUTH_TOKEN"] = "secret-123"
        self.assertEqual(self.client.get("/sessions").status_code, 401)
        self.assertEqual(
            self.client.get("/sessions", headers={"Authorization": "Bearer secret-123"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/sessions", headers={"x-api-key": "secret-123"}).status_code, 200
        )

    def test_rate_limit_returns_429(self):
        class Denied:
            def allow(self, key):
                return False

        original = api_main._rate_limiter
        api_main._rate_limiter = Denied()
        try:
            response = self.client.post("/chat", json={"question": "x"})
            self.assertEqual(response.status_code, 429)
        finally:
            api_main._rate_limiter = original


if __name__ == "__main__":
    unittest.main()
