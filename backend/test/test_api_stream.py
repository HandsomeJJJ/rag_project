"""SSE 流式与访问控制的离线测试。

用模型桩替换 `app.state.rag_service`，因此不需要 API Key、向量库调用或 MCP。
会话目录指向临时目录，避免污染仓库里的 `chat_history/`。
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from fastapi.testclient import TestClient

import api.main as api_main
from core import config


class FakeRagService:
    def __init__(self, deltas):
        self.deltas = deltas

    async def _run_agent_stream(self, question, history, sink, metrics):
        self.history = history
        for delta in self.deltas:
            yield delta
        if isinstance(sink, list):
            sink.append(
                {
                    "cited": [{"article": "第五十八条", "source": "Labor_Law.txt"}],
                    "references": [],
                }
            )
        if isinstance(metrics, dict):
            metrics.update({"evidence_chunks": 6, "tool_rounds": 0, "rewritten": False})

    def shutdown(self):
        pass


class TempHistoryMixin:
    def start_temp_history(self):
        env = patch.dict(os.environ, {"API_USER_TOKENS": "", "API_AUTH_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        limiter = patch.object(api_main, "_rate_limiter", api_main.TokenBucket(5, 50))
        limiter.start()
        self.addCleanup(limiter.stop)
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
            block
            for block in body.split("\n\n")
            if block.startswith("data: ") and "content" in block
        ]
        self.assertGreaterEqual(len(content_frames), 4, "每个模型增量应对应一个 SSE 帧")
        joined = "".join(json.loads(block[len("data: ") :])["content"] for block in content_frames)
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
            json={
                "question": "x",
                "session_id": "chat_doesnotexist0",
                "regenerate_message_index": 0,
            },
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
            self.client.get("/sessions", headers={"Authorization": "secret-123"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(
                "/sessions", headers={"Authorization": "Bearer secret-123"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/sessions", headers={"x-api-key": "secret-123"}).status_code,
            200,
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


class TestSessionProtocol(TempHistoryMixin, unittest.TestCase):
    def setUp(self):
        self.start_temp_history()
        self.client = TestClient(api_main.app)
        self.rag = FakeRagService(["回答"])
        api_main.app.state.rag_service = self.rag

    def test_full_history_paged_metadata_and_replace_by_id(self):
        with patch("memory.history_store._summarize_messages", return_value="摘要"):
            for i in range(8):
                result = self.client.post(
                    "/chat", json={"question": f"Q{i}", "session_id": "chat_demo"}
                )
                self.assertIn("event: done", result.text)
                self.assertNotIn("search_query", result.text)
        summaries = self.client.get("/sessions?q=q0&limit=1").json()
        self.assertEqual(len(summaries), 1)
        self.assertNotIn("messages", summaries[0])
        self.assertEqual(self.client.get("/sessions?offset=1").json(), [])
        detail = self.client.get("/sessions/chat_demo").json()
        self.assertEqual(len(detail["messages"]), 16)
        answer = detail["messages"][1]
        self.assertTrue(answer["sources"]["cited"])
        self.rag.deltas = ["新答"]
        body = {
            "session_id": "chat_demo",
            "question": "Q0",
            "expected_revision": 8,
            "regenerate_message_id": answer["id"],
        }
        result = self.client.post("/chat", json=body)
        self.assertIn("event: done", result.text)
        self.assertEqual(self.rag.history, [])
        after = self.client.get("/sessions/chat_demo").json()
        self.assertEqual(after["messages"][1]["id"], answer["id"])
        self.assertEqual(after["messages"][1]["content"], "新答")
        self.assertEqual(after["messages"][2:], detail["messages"][2:])
        self.assertEqual(self.client.post("/chat", json=body).status_code, 409)

    def test_empty_result_and_io_error_never_done(self):
        body = {"question": "Q", "session_id": "chat_test"}
        self.client.post("/chat", json=body)
        body["regenerate_message_index"] = 1
        self.rag.deltas = [" "]
        result = self.client.post("/chat", json=body)
        self.assertIn("event: error", result.text)
        self.assertNotIn("event: done", result.text)
        self.rag.deltas = ["新答"]
        with patch.object(api_main.store, "commit_turn", side_effect=OSError("test")):
            result = self.client.post("/chat", json=body)
            self.assertIn("event: error", result.text)
            self.assertNotIn("event: done", result.text)
        self.assertEqual(
            self.client.get("/sessions/chat_test").json()["messages"][1]["content"],
            "回答",
        )

    def test_accounts_isolated_and_read_only_upload(self):
        os.environ.update(API_AUTH_TOKEN="admin", API_USER_TOKENS='{"alice":"a","bob":"b"}')
        first = {"x-api-key": "a"}
        other = {"x-api-key": "b"}
        self.assertEqual(self.client.get("/sessions", headers=first).headers["X-Can-Upload"], "0")
        admin = self.client.get("/sessions", headers={"x-api-key": "admin"})
        self.assertEqual(admin.headers["X-Can-Upload"], "1")
        self.client.post(
            "/chat", json={"session_id": "chat_shared", "question": "Q"}, headers=first
        )
        self.assertEqual(len(self.client.get("/sessions", headers=first).json()), 1)
        self.assertEqual(self.client.get("/sessions", headers=other).json(), [])
        self.assertEqual(
            self.client.delete("/sessions/chat_shared", headers=other).status_code, 404
        )
        self.assertEqual(self.client.get("/sessions/chat_shared", headers=other).status_code, 404)
        self.assertEqual(
            self.client.post("/upload", files={"file": ("a.txt", b"x")}, headers=first).status_code,
            403,
        )
        self.assertEqual(self.client.get("/sessions/chat_shared", headers=first).status_code, 200)

    def test_disconnected_regeneration_cannot_commit(self):
        payload = {"session_id": "chat_stop", "question": "Q"}
        self.client.post("/chat", json=payload)
        old = self.client.get("/sessions/chat_stop").json()
        payload.update(regenerate_message_id=old["messages"][1]["id"], expected_revision=1)
        self.rag.deltas = ["草稿"]
        with patch.object(api_main.Request, "is_disconnected", return_value=True):
            response = self.client.post("/chat", json=payload)
        self.assertIn("草稿", response.text)
        self.assertNotIn("event: done", response.text)
        self.assertEqual(self.client.get("/sessions/chat_stop").json(), old)

    def test_upload_request_size_includes_multipart_and_chunked_bodies(self):
        with patch.object(config, "upload_max_bytes", 10):
            size = 1024 * 1024 + 11
            response = self.client.post("/upload", headers={"content-length": str(size)})
            self.assertEqual(response.status_code, 413)
            prefix = (
                b'--abc\r\nContent-Disposition: form-data; name="file"; filename="x.txt"\r\n\r\n'
            )
            response = self.client.post(
                "/upload",
                headers={"Content-Type": "multipart/form-data; boundary=abc"},
                content=iter([prefix, b"x" * size, b"\r\n--abc--\r\n"]),
            )
            self.assertEqual(response.status_code, 413)

    def test_upload_limits(self):
        with patch.object(config, "upload_max_bytes", 10):
            for name, raw, status in [
                ("x.txt", b"x" * 11, 413),
                ("x.txt", b"", 422),
                ("x.txt", b"\xff", 400),
                ("x.doc", b"x", 415),
            ]:
                self.assertEqual(
                    self.client.post("/upload", files={"file": (name, raw)}).status_code,
                    status,
                )


if __name__ == "__main__":
    unittest.main()
