"""不依赖网络与密钥的 Agent 流式链路测试。

用假的 chat model 与假的 MCP 执行器驱动 `_run_agent_stream`，验证：
1) 文本按增量产出（真流式，不是整段一次返回）；
2) 工具调用被反查成 (server, tool) 并执行，结果作为 ToolMessage 回喂；
3) 无工具调用时立即收敛；
4) 轮次用尽后仍有强制兜底输出；
5) sources_sink 收到引用溯源结果。
"""

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langchain_core.documents import Document
from langchain_core.messages import AIMessageChunk, HumanMessage

from agent.mcp_client import MCPToolInfo
from core import config
from generation.rag_service import RagService
from memory import history_store


class FakeChunkModel:
    """按脚本返回若干轮响应；每轮拆成多个 chunk 以模拟逐字输出。"""

    def __init__(self, rounds: list[list[Any]]):
        self.rounds = rounds
        self.calls = 0

    def bind_tools(self, tools):
        return getattr(self, "bound_model", self)

    async def astream(self, messages):
        self.last_messages = list(messages)
        script = self.rounds[min(self.calls, len(self.rounds) - 1)]
        self.calls += 1
        for piece in script:
            yield piece


class FakeExecutor:
    def __init__(self):
        self.executed: list[tuple[str, str, dict]] = []

    def has_tools(self) -> bool:
        return True

    async def alist_tool_infos(self, refresh: bool = False):
        return [MCPToolInfo("web-search", "web_search", "搜索")]

    async def aexecute(
        self, server_name: str, tool_name: str, arguments: dict | None = None
    ) -> str:
        self.executed.append((server_name, tool_name, arguments or {}))
        return "外部搜索结果：2026 年新规已生效"


class FakeRetriever:
    def __init__(self, docs):
        self.docs = docs
        self.queries: list[str] = []

    def retrieve(self, query: str):
        self.queries.append(query)
        return list(self.docs)


def make_service(rounds):
    doc = Document(
        page_content="第五十八条 用人单位有下列情形之一的，应当支付经济补偿。",
        metadata={
            "source": "Labor_Law.txt",
            "chapter": "第七章",
            "section": "",
            "article_no": "第五十八条",
            "chunk_article_end": "第五十八条",
        },
    )
    service = RagService.__new__(RagService)
    service.hybrid_retriever = FakeRetriever([doc])
    service.mcp_executor = FakeExecutor()
    service._binding = None
    service.chat_model = FakeChunkModel(rounds)
    service.vector_service = None
    return service


def collect(service, question, history=None, sink=None):
    async def drive():
        return [c async for c in service._run_agent_stream(question, history or [], sink)]

    return asyncio.run(drive())


class TestAgentStream(unittest.TestCase):
    def setUp(self):
        self._backup = {
            k: getattr(config, k)
            for k in (
                "query_rewrite_enabled",
                "agent_max_tool_rounds",
                "memory_compression_debug",
            )
        }
        config.query_rewrite_enabled = False
        config.agent_max_tool_rounds = 3
        config.memory_compression_debug = False

    def tearDown(self):
        for k, v in self._backup.items():
            setattr(config, k, v)

    def test_plain_answer_streams_in_multiple_deltas(self):
        chunks = [AIMessageChunk(content="初步判定"), AIMessageChunk(content="：成立")]
        service = make_service([chunks])
        deltas = collect(service, "试用期被辞退有补偿吗")
        self.assertGreater(len(deltas), 1, "应当逐块产出而不是整段返回")
        self.assertEqual("".join(deltas), "初步判定：成立")

    def test_tool_call_is_resolved_dispatched_and_stream_continues(self):
        tool_round = [
            AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "name": "mcp_web_search_web_search",
                        "args": {"query": "试用期 补偿 新规", "max_results": 2},
                        "id": "call_1",
                    }
                ],
            )
        ]
        final_round = [AIMessageChunk(content="根据检索结果，")]
        service = make_service([tool_round, final_round + [AIMessageChunk(content="")]])
        deltas = collect(service, "最新规定怎么说")
        self.assertEqual(
            service.mcp_executor.executed,
            [
                (
                    "web-search",
                    "web_search",
                    {"query": "试用期 补偿 新规", "max_results": 2},
                )
            ],
        )
        self.assertIn("根据检索结果，", "".join(deltas))

    def test_citations_written_to_sink(self):
        chunks = [AIMessageChunk(content="依据第五十八条，应当支付经济补偿。")]
        service = make_service([chunks])
        sink: list = []
        collect(service, "有没有补偿", sink=sink)
        self.assertEqual(len(sink), 1)
        payload = sink[0]
        self.assertEqual([c["article"] for c in payload["cited"]], ["第五十八条"])
        self.assertEqual(payload["cited"][0]["source"], "Labor_Law.txt")
        self.assertTrue(payload["references"])

    def test_query_rewrite_falls_back_to_original_question(self):
        """改写失败（模型不可用）时检索必须继续，且用原问题。"""
        config.query_rewrite_enabled = True
        service = make_service([[AIMessageChunk(content="答复")]])
        history = [
            HumanMessage(content="试用期被辞退有补偿吗"),
            AIMessageChunk(content="依据第四十六条，用人单位可以解除劳动合同。"),
        ]

        with patch(
            "generation.rag_service._build_light_model",
            side_effect=RuntimeError("no network / no key in CI"),
        ):

            async def drive():
                return [c async for c in service._run_agent_stream("那第二种情形呢", history)]

            deltas = asyncio.run(drive())

        self.assertEqual("".join(deltas), "答复")
        self.assertEqual(service.hybrid_retriever.queries, ["那第二种情形呢"])

    def test_exhaustion_uses_unbound_model_and_only_commits_final_answer(self):
        request = AIMessageChunk(
            content="",
            tool_calls=[
                {
                    "name": "mcp_web_search_web_search",
                    "args": {"query": "示例"},
                    "id": "call_1",
                }
            ],
        )
        service = make_service([[AIMessageChunk(content="最终答复")]])
        bound = FakeChunkModel([[request]])
        service.chat_model.bound_model = bound
        self.assertEqual(collect(service, "请核验"), ["最终答复"])
        self.assertEqual(bound.calls, config.agent_max_tool_rounds)
        self.assertEqual(len(service.mcp_executor.executed), config.agent_max_tool_rounds)
        self.assertEqual(service.chat_model.calls, 1)

    def test_empty_reply_and_repeated_tools_raise_without_sources(self):
        request = AIMessageChunk(
            content="",
            tool_calls=[{"name": "mcp_web_search_web_search", "args": {}, "id": "call_1"}],
        )
        for chunk in (request, AIMessageChunk(content="   ")):
            with self.subTest(content=chunk.content):
                sink = []
                with self.assertRaises(ValueError):
                    collect(make_service([[chunk]]), "请核验", sink=sink)
                self.assertEqual(sink, [])

    def test_truncated_answer_does_not_publish_sources(self):
        sink = []
        service = make_service(
            [
                [
                    AIMessageChunk(content="片段"),
                    AIMessageChunk(content="", response_metadata={"finish_reason": "length"}),
                ]
            ]
        )
        with self.assertRaises(ValueError):
            collect(service, "提问", sink=sink)
        self.assertEqual(sink, [])

    def test_rewrite_runs_async_and_keeps_explicit_article(self):
        config.query_rewrite_enabled = True
        service = make_service([[AIMessageChunk(content="答复")]])
        history = [HumanMessage(content="问题"), AIMessageChunk(content="前文")]
        model = AsyncMock()
        model.ainvoke.return_value = AIMessageChunk(content="独立问题")
        with patch("generation.rag_service._build_light_model", return_value=model):
            collect(service, "那呢", history)
            collect(service, "《劳动法》第5条", history)
        self.assertEqual(service.hybrid_retriever.queries, ["独立问题", "《劳动法》第5条"])
        model.ainvoke.assert_awaited_once()

    def test_metadata_prompt_and_metrics_do_not_echo_query(self):
        service = make_service([[AIMessageChunk(content="[1]《劳动法》第五十八条")]])
        docs = service.hybrid_retriever.docs
        docs[0].metadata.update(law_name="劳动法", version="v1", evidence_truncated=True)
        service.hybrid_retriever.retrieve_with_metrics = lambda query: (
            docs,
            {"search_query": query, "reranked": False, "rerank_attempted": True},
        )
        metrics, sources = {}, []

        async def run():
            return [s async for s in service._run_agent_stream("隐私问题", [], sources, metrics)]

        asyncio.run(run())
        prompt = service.chat_model.last_messages[0].content
        self.assertIn("[1]《劳动法》第五十八条", prompt)
        self.assertIn("版本标识 v1", prompt)
        self.assertIn("证据已按字符预算截断", prompt)
        self.assertEqual(sources[0]["cited"][0]["version"], "v1")
        self.assertTrue(metrics["rerank_attempted"])
        self.assertFalse(metrics["reranked"])
        self.assertNotIn("隐私问题", str(metrics))

    def test_slow_retrieval_yields_event_loop_and_limits_parallel_calls(self):
        service = make_service([[AIMessageChunk(content="答复")]])
        release = threading.Event()
        active, peak = 0, 0
        lock = threading.Lock()

        def retrieve(query):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                self.assertTrue(release.wait(timeout=2), "检索阻塞了事件循环")
                time.sleep(0.02)
                return service.hybrid_retriever.docs
            finally:
                with lock:
                    active -= 1

        service.hybrid_retriever.retrieve = retrieve

        async def drive():
            return [c async for c in service._run_agent_stream("提问", [])]

        async def run():
            asyncio.get_running_loop().call_later(0.05, release.set)
            return await asyncio.gather(drive(), drive())

        with patch.object(config, "rag_max_concurrency", 1):
            self.assertEqual(asyncio.run(run()), [["答复"], ["答复"]])
        self.assertEqual(peak, 1)

    def test_sync_bridge_closing_stops_generation_without_write(self):
        closed = threading.Event()

        async def chunks(*args):
            try:
                yield "开头"
                await asyncio.sleep(30)
            finally:
                closed.set()

        service = make_service([])
        service._run_agent_stream = chunks
        self.addCleanup(service.shutdown)
        with (
            patch.object(history_store, "load_context", return_value=([], 0)),
            patch.object(history_store, "commit_turn") as commit,
        ):
            stream = service.stream_sync("示例", "chat_demo")
            self.assertEqual(next(stream), "开头")
            stream.close()
            self.assertTrue(closed.wait(2))
            commit.assert_not_called()

    def test_sync_bridge_reuses_loop_and_writes_only_on_success(self):
        service = make_service([[AIMessageChunk(content="答复")]])
        self.addCleanup(service.shutdown)
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(config, "chat_history_directory", folder),
        ):
            for i in (1, 2):
                self.assertEqual(
                    list(service.stream_sync("示例", "chat_demo", owner="a")), ["答复"]
                )
                history, revision = history_store.load_context("chat_demo", owner="a")
                self.assertEqual(len(history), 2 * i)
                self.assertEqual(revision, i)
            self.assertEqual(history_store.load_context("chat_demo", owner="b"), ([], 0))


if __name__ == "__main__":
    unittest.main()
