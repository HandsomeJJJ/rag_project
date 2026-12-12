"""使用真实 API、检索和会话存储，隔离模型与嵌入服务。"""

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessageChunk

from agent.mcp_client import MCPClientManager
from api import main
from core import config
from generation.rag_service import RagService
from ingestion.ingest_service import KnowledgeBaseService
from memory import history_store


class LocalEmbedding:
    def embed_documents(self, texts):
        return [[0.1, 0.2] for _ in texts]

    def embed_query(self, text):
        raise AssertionError("明确的单法条查询应走精确检索")


class LocalChat:
    async def astream(self, messages):
        yield AIMessageChunk(content="参考")
        yield AIMessageChunk(content="[1]《示例法》第二条。")


class TestOfflineIntegration(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(
            patch.multiple(
                config,
                persist_directory=str(root / "index"),
                chat_history_directory=str(root / "sessions"),
                retrieval_source_filter="",
                rerank_enabled=False,
                rate_limit_enabled=False,
            )
        )
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "API_AUTH_TOKEN": "",
                    "API_USER_TOKENS": "",
                    "ANONYMIZED_TELEMETRY": "False",
                },
            )
        )
        stack.enter_context(
            patch(
                "generation.rag_service.DashScopeEmbeddings",
                return_value=LocalEmbedding(),
            )
        )
        stack.enter_context(
            patch(
                "ingestion.ingest_service.DashScopeEmbeddings",
                return_value=LocalEmbedding(),
            )
        )
        stack.enter_context(
            patch("generation.rag_service._build_chat_model", return_value=LocalChat())
        )
        stack.enter_context(
            patch.object(
                MCPClientManager,
                "from_environment",
                return_value=MCPClientManager([]),
            )
        )

    def test_streamlit_upload_and_streamed_answer(self):
        """实际经过 st.write_stream，防止 PyArrow 运行时不兼容被页面捕获后漏报。"""
        from streamlit.testing.v1 import AppTest

        pages = Path(__file__).resolve().parents[1] / "app"
        service = RagService()
        self.addCleanup(service.shutdown)
        document = BytesIO("示例法\n第一条 首条示例\n第二条 次条示例".encode())
        document.name = "example.txt"
        # 当前 AppTest 无文件选择器赋值接口，只替换选取的文件和缓存的全局实例。
        with (
            patch("app.common.get_knowledge_base", return_value=KnowledgeBaseService()),
            patch("streamlit.file_uploader", return_value=document),
        ):
            upload = AppTest.from_file(str(pages / "streamlit_upload.py"), default_timeout=30).run()
            upload.button[0].click().run()
            self.assertFalse(upload.exception or upload.error)
            self.assertIn("[Success]", upload.info[0].value)
        with patch("app.common.get_rag", return_value=service):
            chat = AppTest.from_file(str(pages / "streamlit_chat.py"), default_timeout=30).run()
            chat.chat_input[0].set_value("《示例法》第2条").run()
            self.assertFalse(chat.exception or chat.error)
            self.assertIn("参考[1]《示例法》第二条。", [m.value for m in chat.markdown])
            self.assertTrue(any(item.value.startswith("第二条 次条示例") for item in chat.text))
            saved = history_store.get_session(chat.session_state.sid)
            self.assertEqual(len(saved["messages"]), 2)
            reference = saved["messages"][1]["sources"]["cited"][0]
            self.assertEqual(reference["source"], "example.txt")

    def test_upload_to_stream_to_saved_citation(self):
        with TestClient(main.app) as client:
            content = "示例法\n第一条 首条示例\n第二条 次条示例".encode()
            uploaded = client.post("/upload", files={"file": ("example.txt", content)})
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            reply = client.post(
                "/chat",
                json={"session_id": "chat_sample", "question": "《示例法》第2条"},
            )
            self.assertIn("event: done", reply.text)
            trace = json.loads(reply.text.split("event: trace\ndata: ")[1].split("\n\n")[0])
            self.assertEqual(trace["retrieval_mode"], "exact")
            self.assertFalse(trace["rerank_attempted"])
            output = client.get("/sessions/chat_sample").json()["messages"][-1]
            self.assertEqual(output["id"], trace["message_id"])
            self.assertEqual(output["content"], "参考[1]《示例法》第二条。")
            cited = output["sources"]["cited"]
            self.assertEqual(len(cited), 1)
            self.assertEqual(cited[0]["source"], "example.txt")
            self.assertTrue(cited[0]["preview"].startswith("第二条 次条示例"))


if __name__ == "__main__":
    unittest.main()
