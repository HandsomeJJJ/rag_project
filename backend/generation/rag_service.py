from __future__ import annotations

import asyncio
import json
import queue
import threading
from typing import Any, AsyncIterator

from langchain_core.documents import Document
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableLambda
from langchain_core.runnables.history import RunnableWithMessageHistory
from langchain_community.embeddings import DashScopeEmbeddings

from agent.mcp_client import MCPClientManager
from agent.tool_executor import (
    MCPToolExecutor,
    MCPToolRegistry,
    build_mcp_tool,
    build_mcp_tools,
)
from core import config
from core.llm_factory import build_chat_model
from generation.citations import extract_citations
from infra.vector_store import VectorStoreService
from memory.history_store import get_history
from retrieval.hybrid_retriever import HybridRetrieverService
from retrieval.neighbor_expansion import expand_with_neighbors
from retrieval.reranker import build_rerank_fn


# 方便观察每轮 Agent 交互的输出内容
def _print_debug_block(title: str, body: str) -> None:
    if not bool(getattr(config, "memory_compression_debug", False)):
        return
    print("=" * 20)
    print(title)
    print(body)
    print("=" * 20)


class RagService:
    def __init__(self):
        self.vector_service = VectorStoreService(
            embedding=DashScopeEmbeddings(model=config.embedding_model_name)
        )
        # 精排开启时，RRF 先出更大的候选池再交给 cross-encoder。
        self.rerank_fn = build_rerank_fn()
        self.hybrid_retriever = HybridRetrieverService(
            get_vector_docs=self.vector_service.get_vector_docs,
            get_all_docs=self.vector_service.get_all_documents,
            vector_k=config.hybrid_vector_k,
            bm25_k=config.hybrid_bm25_k,
            final_k=config.hybrid_final_k,
            rrf_k=config.hybrid_rrf_k,
            candidate_k=config.rerank_candidate_k if self.rerank_fn else config.hybrid_final_k,
            rerank_fn=self.rerank_fn,
            expansion_fn=self._build_expansion_fn(),
        )
        self.mcp_manager = MCPClientManager.from_environment(persistent=config.mcp_persistent)
        self.mcp_manager.start()
        self.mcp_executor = MCPToolExecutor(self.mcp_manager)
        self.chat_model = _build_chat_model()
        self.tool_registry = MCPToolRegistry([])
        self.tool_model = self._build_tool_model()
        self.chain = self._build_chain()

    def shutdown(self) -> None:
        """释放长驻 MCP 子进程。"""
        self.mcp_manager.shutdown()

    def _build_expansion_fn(self):
        if not bool(getattr(config, "neighbor_expansion_enabled", False)):
            return None

        def _expand(docs: list[Document]) -> list[Document]:
            return expand_with_neighbors(
                docs,
                self.vector_service.get_all_documents(),
                articles_per_side=config.neighbor_articles_per_side,
                max_total_chars=config.evidence_max_chars,
            )

        return _expand

    # 历史会话链：内部是 async 生成器，`.astream()` 产出真实增量。
    def _build_chain(self):
        async def agent(value: dict[str, Any]) -> AsyncIterator[str]:
            async for delta in self._run_agent_stream(
                str(value.get("input", "")),
                value.get("history", []) or [],
                value.get("sources_sink"),
                value.get("metrics_sink"),
            ):
                yield delta

        chain = RunnableLambda(agent)

        return RunnableWithMessageHistory(
            chain,
            get_history,
            input_messages_key="input",
            history_messages_key="history",
        )

    def stream_sync(
        self,
        question: str,
        session_id: str,
        sources_sink: list | None = None,
        metrics_sink: dict | None = None,
    ):
        """同步消费入口：在独立线程与独立事件循环上驱动 astream。

        RunnableLambda 包 async 生成器后 **不能** 用 `.stream()`（LangChain 会直接
        抛 "Cannot stream a coroutine function synchronously"），Streamlit Demo 走这里。
        """
        out: queue.Queue = queue.Queue()

        async def drive() -> None:
            try:
                async for chunk in self.chain.astream(
                    {
                        "input": question,
                        "sources_sink": sources_sink if sources_sink is not None else [],
                        "metrics_sink": metrics_sink if metrics_sink is not None else {},
                    },
                    config.build_session_config(session_id),
                ):
                    out.put(("chunk", str(chunk)))
                out.put(("done", None))
            except BaseException as exc:  # 交回调用方处理
                out.put(("error", exc))

        def runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(drive())
            finally:
                loop.close()

        threading.Thread(target=runner, name="rag-sync-stream-bridge", daemon=True).start()

        while True:
            kind, value = out.get()
            if kind == "chunk":
                yield value
            elif kind == "error":
                raise value
            else:
                return

    # 绑定工具到模型：优先逐工具真实 schema，其次通用元工具，最后裸模型。
    def _build_tool_model(self):
        if not self.mcp_executor.has_tools():
            return self.chat_model

        tools: list[Any] = []
        if bool(getattr(config, "mcp_per_tool_schema", True)):
            try:
                infos = self.mcp_executor.list_tool_infos()
                tools = build_mcp_tools(self.mcp_executor, infos)
                self.tool_registry = MCPToolRegistry(infos)
            except Exception as exc:
                print(f"[MCP] 逐工具 schema 构造失败，改用元工具: {exc}")
                tools = []

        if not tools:
            tools = [build_mcp_tool(self.mcp_executor)]

        try:
            return self.chat_model.bind_tools(tools)
        except Exception as exc:
            print(f"[MCP] bind_tools 失败，退回无工具模式: {exc}")
            return self.chat_model

    # 格式化文档
    def _format_document(self, docs: list[Document]) -> str:
        if not docs:
            return "无相关参考资料"
        evidence_lines = []
        # 遍历检索到的文档
        for i, doc in enumerate(docs, start=1):
            meta = doc.metadata or {}
            source = meta.get("source", "")
            chapter = meta.get("chapter", "")
            article = meta.get("article_no", "")
            expanded = "（相邻条文自动补齐）" if meta.get("expanded") else ""
            score = meta.get("rerank_score")
            score_text = f" rerank={score}" if score is not None else ""
            evidence_lines.append(
                f"[{i}] source={source} chapter={chapter} article={article}{expanded}{score_text}\n"
                f"原文片段：{doc.page_content}"
            )
        return "\n\n".join(evidence_lines)

    def _build_system_prompt(self, local_context: str, tool_catalog: str) -> str:
        return (
            "你是一位拥有多年实务经验的**劳动法与教育法专业助手**，同时可以在需要时调用外部 MCP 工具获取最新信息。"
            "你的目标是：先结合本地检索证据回答；如果问题涉及最新法规、外部系统查询、企业信息或本地知识不足，再调用 MCP 工具补充数据。"
            "\n\n【输出结构要求】"
            "\n### ⚖️ 初步判定"
            "\n### 🔍 深度分析"
            "\n### ⚠️ 风险预警与待核实点"
            "\n### 📜 免责声明"
            "\n\n【规则】"
            "\n- 优先使用本地检索证据；证据不足时再调用工具。"
            "\n- 引用本地条文时务必写出具体条号（例如「第X条」），便于用户核对原文。"
            "\n- 每次工具调用都要尽量最小化，调用后综合工具结果与本地证据再作答。"
            "\n- 若当前没有可用 MCP 工具，请诚实说明无法联网或查询外部系统。"
            "\n- 严格禁止编造法条、数据或外部查询结果。"
            "\n- 保持专业、理性且有同理心。"
            f"\n\n【本地检索证据】\n{local_context}"
            f"\n\n【可用外部 MCP 工具】\n{tool_catalog}"
        )

    # 多轮追问改写：历史里的指代（"那第二种情形呢"）先变成可独立检索的问题。
    def _rewrite_query(self, question: str, history: list[BaseMessage]) -> str:
        if not bool(getattr(config, "query_rewrite_enabled", False)):
            return question
        if len(history) < int(getattr(config, "query_rewrite_min_history_messages", 2)):
            return question

        recent = history[-4:]
        lines = []
        for message in recent:
            label = {"human": "用户", "ai": "助手"}.get(message.type, "系统")
            lines.append(f"[{label}] {str(message.content)[:200]}")
        prompt = (
            "你是检索查询改写器。请把下面的最新追问改写成**一个可独立检索的完整问题**："
            "补全指代对象、保留原始意图、不要回答问题本身，只输出问题文本，不超过 40 字。\n\n"
            f"对话片段：\n{chr(10).join(lines)}\n\n最新追问：{question}"
        )
        try:
            response = _build_light_model().invoke(prompt)
            rewritten = str(getattr(response, "content", response)).strip()
            rewritten = rewritten.splitlines()[0] if rewritten else ""
            limit = int(getattr(config, "query_rewrite_max_chars", 120))
            if rewritten and len(rewritten) <= limit and rewritten != question:
                _print_debug_block("Query rewrite", f"{question} -> {rewritten}")
                return rewritten
        except Exception as exc:
            print(f"[REWRITE] 改写失败，使用原问题检索: {type(exc).__name__}: {exc}")
        return question

    # 兼容不同版本的 LangChain 和底层模型返回的 Tool Call 格式。
    def _parse_tool_call(self, message: AIMessage) -> list[dict[str, Any]]:
        tool_calls = getattr(message, "tool_calls", None) or []
        parsed_calls: list[dict[str, Any]] = []
        for call in tool_calls:
            if isinstance(call, dict):
                parsed_calls.append(call)
                continue
            name = getattr(call, "name", None)
            args = getattr(call, "args", None)
            call_id = getattr(call, "id", None) or getattr(call, "tool_call_id", None)
            if name is not None:
                parsed_calls.append({"name": name, "args": args or {}, "id": call_id})
        return parsed_calls

    def _tool_message_from_result(self, tool_call: dict[str, Any], result_text: str) -> ToolMessage:
        call_id = str(tool_call.get("id") or tool_call.get("tool_call_id") or "").strip()
        if not call_id:
            call_id = "mcp_call"
        return ToolMessage(
            content=result_text,
            tool_call_id=call_id,
            name=str(tool_call.get("name") or ""),
        )

    def _extract_text(self, message: AIMessage) -> str:
        content = getattr(message, "content", "")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for item in content:
                text = getattr(item, "text", None)
                if text:
                    parts.append(str(text))
                elif isinstance(item, dict) and item.get("text"):
                    parts.append(str(item["text"]))
            return "\n".join(parts).strip()
        return str(content).strip()

    def _normalize_tool_args(self, args: Any) -> dict[str, Any]:
        if isinstance(args, dict):
            return args
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
            except json.JSONDecodeError:
                return {"value": args}
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        return {"value": args}

    async def _dispatch_tool_call(self, tool_call: dict[str, Any]) -> str:
        """把模型给的绑定名反查成 (server, tool)；元工具形式则直接读参数。"""
        name = str(tool_call.get("name") or "")
        tool_args = self._normalize_tool_args(tool_call.get("args") or {})

        resolved = self.tool_registry.resolve(name)
        if resolved:
            server_name, real_tool = resolved
            arguments = {
                key: value for key, value in tool_args.items() if value is not None
            }
        else:
            server_name = str(tool_args.get("server_name") or "").strip()
            real_tool = str(tool_args.get("tool_name") or name).strip()
            arguments = self._normalize_tool_args(tool_args.get("arguments") or {})

        try:
            return await self.mcp_executor.aexecute(server_name, real_tool, arguments)
        except Exception as exc:
            return f"MCP 工具调用失败: {exc}"

    async def _stream_round(self, model, messages: list[BaseMessage], out: dict):
        """流式跑一轮：向调用方转发文本增量，同时把聚合结果写进 out。"""
        aggregated = None
        text_parts: list[str] = []
        async for chunk in model.astream(messages):
            aggregated = chunk if aggregated is None else aggregated + chunk
            delta = chunk.content if isinstance(chunk.content, str) else self._extract_text(chunk)
            if delta:
                text_parts.append(delta)
                yield delta
        out["aggregate"] = aggregated
        out["text"] = "".join(text_parts)

    async def _run_agent_stream(
        self,
        question: str,
        history: list[BaseMessage],
        sources_sink: list | None = None,
        metrics_sink: dict | None = None,
    ) -> AsyncIterator[str]:
        search_query = self._rewrite_query(question, history)
        local_docs = self.hybrid_retriever.retrieve(search_query)
        local_context = self._format_document(local_docs)
        try:
            tool_catalog = self.mcp_executor.describe_tools_text(refresh=False)
        except Exception as exc:
            tool_catalog = f"当前无法加载外部 MCP 工具: {exc}"

        messages: list[BaseMessage] = [
            SystemMessage(content=self._build_system_prompt(local_context, tool_catalog))
        ]
        messages.extend(history)
        messages.append(HumanMessage(content=question))

        model = self.tool_model if self.mcp_executor.has_tools() else self.chat_model

        max_rounds = int(getattr(config, "agent_max_tool_rounds", 3))
        final_text = ""
        tool_round_count = {"value": 0}

        async def run_rounds():
            nonlocal final_text
            for round_idx in range(max_rounds):
                round_out: dict[str, Any] = {}
                async for delta in self._stream_round(model, messages, round_out):
                    yield delta
                aggregate = round_out.get("aggregate")
                round_text = round_out.get("text", "")

                tool_calls = self._parse_tool_call(aggregate) if aggregate is not None else []
                if not tool_calls:
                    final_text = round_text or (
                        self._extract_text(aggregate) if aggregate is not None else ""
                    )
                    _print_debug_block(f"Agent round {round_idx + 1}", final_text)
                    return

                messages.append(AIMessage(content=round_text, tool_calls=tool_calls))
                tool_round_count["value"] += 1
                for tool_call in tool_calls:
                    result_text = await self._dispatch_tool_call(tool_call)
                    messages.append(self._tool_message_from_result(tool_call, result_text))

            # 轮次用尽仍想调工具：强制再要一次文本答复，保证一定有面向用户的输出。
            round_out = {}
            async for delta in self._stream_round(model, messages, round_out):
                yield delta
            final_text = round_out.get("text", "") or (
                self._extract_text(round_out.get("aggregate"))
                if round_out.get("aggregate") is not None
                else ""
            )

        async for delta in run_rounds():
            yield delta

        if metrics_sink is not None:
            metrics_sink.update(
                {
                    "search_query": search_query,
                    "rewritten": search_query != question,
                    "evidence_chunks": len(local_docs),
                    "expanded_chunks": sum(
                        1 for doc in local_docs if (doc.metadata or {}).get("expanded")
                    ),
                    "reranked": self.rerank_fn is not None,
                    "tool_rounds": tool_round_count["value"],
                    "mcp_live": self.mcp_executor.client_manager.has_live_servers()
                    if hasattr(self.mcp_executor, "client_manager")
                    else False,
                }
            )

        if sources_sink is not None:
            try:
                sources_sink.append(extract_citations(final_text, local_docs))
            except Exception as exc:
                print(f"[CITATION] 溯源抽取失败: {type(exc).__name__}: {exc}")


# 初始化llm：统一走 core.llm_factory，保证与摘要/改写用的是同一套回退顺序。
def _build_chat_model():
    return build_chat_model(config.chat_model_name)


def _build_light_model():
    return build_chat_model(config.light_model_name)
