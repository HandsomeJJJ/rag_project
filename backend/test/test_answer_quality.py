"""真实 SQLite、查询规划和 SSE，工具与模型全部离线替代。"""

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from langchain_core.documents import Document
from langchain_core.messages import AIMessageChunk, HumanMessage
from test_agent_stream import collect, make_service

from api import main
from core import config
from generation.planning import merge_evidence, plan_questions
from generation.verification import official_links, verify
from ingestion import official
from ingestion.ingest_service import prepare_document
from memory import history_store
from retrieval.hybrid_retriever import HybridRetrieverService
from servers.web_search_mcp import prioritize


def sample(body="第一条 不得收取押金。期限为三十日。", **meta):
    return Document(
        page_content=body,
        metadata={
            "law_name": "测试法",
            "source": "测试法.txt",
            "article_no": "第一条",
            "version": "sample",
            "status": "已核对来源",
            **meta,
        },
    )


class TestReview(unittest.TestCase):
    def test_counts_quotes_conflicts_and_invalid_markers(self):
        answer = "[1]《测试法》第1条可以收取押金，期限为45天，“不存在的引用内容”。[99]"
        warnings = verify(answer, [sample()])["warnings"]
        for part in ("45天", "相反", "引文", "编号"):
            self.assertIn(part, str(warnings))
        self.assertFalse(verify("[1]《测试法》第1条期限为30天。", [sample()])["warnings"])
        self.assertTrue(verify("必须收取全部费用。", [sample()])["warnings"])

    def test_partial_article_never_labels_a_fragment_complete(self):
        chopped = sample(article_piece_total=2, article_piece=1)
        result = verify("[1]《测试法》第1条", [chopped])
        self.assertTrue(result["cited"][0]["partial"])
        self.assertFalse(result["cited"][0]["text"])
        self.assertTrue(result["unresolved"])
        next_doc = sample("后半部分", article_piece=2, article_piece_total=2)
        item = verify("[1]《测试法》第1条", [chopped, next_doc])["cited"][0]
        self.assertIn("后半部分", item["text"])
        self.assertFalse(item["partial"])

    def test_optional_review_rejects_fabricated_claim_or_failure(self):
        svc = make_service([[AIMessageChunk(content="测试内容")]])
        self.addCleanup(svc.shutdown)
        svc._light_model = AsyncMock()

        async def run():
            for text, needle in [
                ('{"issues":[{"claim":"测试内容","reason":"缺依据"}]}', "缺依据"),
                ('{"issues":[{"claim":"虚构的话","reason":"错"}]}', "未完成"),
                ("bad", "未完成"),
            ]:
                svc._light_model.ainvoke.return_value = AIMessageChunk(content=text)
                result = await svc._review("测试内容", [sample()])
                self.assertIn(needle, result[0])

        asyncio.run(run())

    def test_official_search_ignores_misleading_domains(self):
        bad = {"url": "https://official.gov.cn.other.test/info", "title": "无关", "snippet": ""}
        good = {
            "url": "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.moe.gov.cn%2F",
            "title": "官网",
            "snippet": "2021年4月30日",
        }
        selected = prioritize([bad, good], 1)
        self.assertEqual(selected[0]["snippet_date"], "2021-04-30")
        links = official_links(json.dumps({"results": [bad, *selected]}))
        self.assertEqual(links, [{"title": "官网", "url": "https://www.moe.gov.cn/"}])
        self.assertFalse(official_links("工具服务连接失败"))

    def test_generic_request_cannot_be_supported_by_accidental_match(self):
        doc = sample("第一条 依法制定计划。")
        retriever = HybridRetrieverService(lambda *_: [doc], lambda: [doc])
        self.assertFalse(retriever.retrieve("请制定一份旅行计划"))
        self.assertTrue(retriever.retrieve("如何依法制定计划"))
        self.assertTrue(retriever.retrieve("帮我解释劳动合同中的培训计划"))

    def test_short_article_can_compete_for_reranking_within_budget(self):
        docs = [
            sample(f"第{n}条 内容{n}", article_no=f"第{n}条", chunk_id=str(n)) for n in range(1, 6)
        ]

        def rank(query, candidates, limit):
            self.assertEqual(len(candidates), 4)
            self.assertEqual(candidates[:2], docs[:2])
            self.assertIn(docs[-1], candidates)
            return [
                candidates[2].model_copy(
                    update={"metadata": {**candidates[2].metadata, "rerank_score": 0.98}}
                )
            ]

        retriever = HybridRetrieverService(
            lambda *_: [],
            lambda: docs,
            vector_k=0,
            candidate_k=4,
            final_k=2,
            rerank_fn=rank,
            expand_neighbors=True,
        )
        snapshot = retriever.snapshot()
        with (
            patch.object(retriever, "_recall", return_value=docs[:4]),
            patch.object(type(snapshot), "supplementary", return_value=[docs[-1]]),
        ):
            hits, meta = retriever.retrieve_with_metrics("内容")
            self.assertTrue(meta["reranked"])
            self.assertEqual(hits[0].metadata["chunk_id"], "5")

    def test_history_and_scope(self):
        history = [HumanMessage(content="请查《劳动法》")]
        q = plan_questions("那第41至44条呢", history, {"劳动法"})
        self.assertIn("《劳动法》第41条至第44条", q[0])
        self.assertEqual(
            plan_questions("第1条", [HumanMessage(content="《劳动法》和《教育法》")], set()), []
        )
        self.assertEqual(plan_questions("天气预报", [], set()), [])
        self.assertTrue(plan_questions("高温天气工作补贴", [], set()))
        groups = plan_questions("拖欠工资，又要求我加班，还要辞退我怎么办", [], set())
        self.assertEqual(len(groups), 3)
        a, b, c = [sample("第一条 " + x) for x in "甲乙丙"]
        group = merge_evidence([[a, c], [b, a]], 10)
        self.assertEqual([d.page_content for d in group], [a.page_content, b.page_content])
        self.assertTrue(group[-1].metadata["evidence_truncated"])
        self.assertNotIn("evidence_truncated", b.metadata)

    def test_historical_scope_does_not_leak_to_current_requests(self):
        history = [HumanMessage(content="《刑法》第17条（1997年版）")]
        self.assertIn("1997年版", plan_questions("那第18条呢？", history, {"刑法"})[0])
        self.assertNotIn("1997", plan_questions("现行第18条呢？", history, {"刑法"})[0])
        self.assertNotIn("1997", plan_questions("第18条（2023年版）", history, {"刑法"})[0])
        self.assertTrue(plan_questions("我写了一个程序，著作权归谁", [], set()))
        self.assertFalse(plan_questions("帮我编写一个排序函数", [], set()))

    def test_verbatim_and_clarification_skip_chat_model(self):
        service = make_service([[AIMessageChunk(content="意外的模型回复")]])
        self.addCleanup(service.shutdown)
        service.hybrid_retriever = HybridRetrieverService(
            lambda *_: [], lambda: [sample()], vector_k=0
        )
        sink = []
        answer = collect(service, "《测试法》第1条原文", sink=sink)
        self.assertIn("不得收取押金", "".join(answer))
        self.assertEqual(sink[0]["cited"][0]["text"], sample().page_content)
        self.assertIn("哪部法律", collect(service, "那第1条呢")[0])
        self.assertIn("未收录", collect(service, "《未收录法》第1条")[0])
        self.assertIn("缺失", collect(service, "《测试法》第888条")[0])
        self.assertEqual(service.chat_model.calls, 0)

    def test_web_fallback_sends_only_law_name(self):
        service = make_service([])
        self.addCleanup(service.shutdown)
        service.hybrid_retriever = HybridRetrieverService(lambda *_: [], lambda: [], vector_k=0)
        service.mcp_executor.aexecute = AsyncMock(
            return_value=json.dumps(
                {"results": [{"title": "教育", "url": "https://www.moe.gov.cn/"}]}
            )
        )
        sink = []
        collect(service, "我的号码是123456789，请联网查《教育法》最新规定", sink=sink)
        args = service.mcp_executor.aexecute.call_args.args[2]
        self.assertNotIn("123456789", str(args))
        self.assertIn("教育法", args["query"])
        self.assertEqual(len(sink[0]["links"]), 1)
        self.assertEqual(service.chat_model.calls, 0)


class TestSources(unittest.TestCase):
    def test_date_participates_in_content_version(self):
        def version(year):
            return prepare_document(
                f"示例法\n（{year}年1月1日修订，2024年7月1日起施行）\n第一条 内容", "示例法.txt"
            )[1][0]

        self.assertNotEqual(version(2020)["version"], version(2021)["version"])
        self.assertEqual(version(2020)["effective_date"], "2024-07-01")

    def test_atomic_publish_and_invalid_download(self):
        content = official.extract(
            "<p>目录</p><p>第一章 正文</p><p>第一条 范围</p><p>第二条 条件</p><p>关闭</p>", "示例法"
        )
        spec = {
            "name": "示例法",
            "digest": official.digest(content),
            "count": 2,
            "last": 2,
            "revision_date": "2000-02-01",
            "effective_date": "2000-03-01",
            "url": "https://www.moe.gov.cn/",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "persist_directory", directory),
            patch.object(official, "SOURCES", [spec]),
            patch.object(official, "download", return_value=content) as get,
        ):
            official.sync(True)
            doc = official.load_documents()[0]
            self.assertNotIn("关闭", doc.page_content)
            self.assertEqual(doc.metadata["status"], "已核对来源")
            before = official.path().read_bytes()
            get.return_value = content + "错"
            with self.assertRaises(ValueError):
                official.sync(True)
            self.assertEqual(before, official.path().read_bytes())
            with self.assertRaises(ValueError):
                official.validate({**spec, "count": 1}, content)
            self.assertFalse(list(official.supplement([], "其他法.txt")))

    def test_library_feedback_owner_and_regeneration(self):
        svc = HybridRetrieverService(
            lambda *_: [], lambda: [sample("第一条 一\n第二条 甲乙")], vector_k=0
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "chat_history_directory", directory),
            patch.dict(
                os.environ, {"API_AUTH_TOKEN": "admin", "API_USER_TOKENS": '{"bob":"second"}'}
            ),
            patch.object(
                main.app.state, "rag_service", SimpleNamespace(hybrid_retriever=svc), create=True
            ),
        ):
            client = TestClient(main.app)
            self.addCleanup(client.close)
            self.assertEqual(client.get("/library").status_code, 401)
            client.headers["Authorization"] = "Bearer admin"
            self.assertEqual(client.get("/library").json()["laws"][0]["article_count"], 2)
            for q in ("2", "《测试法》第2条", "甲乙", "第二条"):
                row = client.get("/library/articles", params={"q": q}).json()
                self.assertEqual(row["total"], 1)
                self.assertEqual(row["items"][0]["text"], "第二条 甲乙")
            self.assertFalse(client.get("/library/articles?version=old").json()["total"])
            sid = "chat_review"
            mid, rev = history_store.commit_turn(sid, "提问", "回答", {}, expected_revision=0)
            url = f"/sessions/{sid}/messages/{mid}/feedback"
            data = {"rating": "down", "note": "复核来源"}
            self.assertEqual(
                client.post(url, json=data, headers={"Authorization": "Bearer second"}).status_code,
                404,
            )
            self.assertEqual(
                client.post(url, json={**data, "expected_revision": 0}).status_code, 409
            )
            self.assertEqual(client.post(url, json=data).json()["feedback"], data)
            record = history_store.get_session(sid)
            self.assertEqual(record["revision"], rev)
            self.assertEqual(record["messages"][-1]["feedback"], data)
            self.assertTrue(history_store.set_feedback(sid, mid, None))
            history_store.set_feedback(sid, mid, data)
            history_store.commit_turn(
                sid, "提问", "新回答", {}, expected_revision=rev, replace_id=mid
            )
            self.assertIsNone(history_store.get_session(sid)["messages"][-1]["feedback"])
