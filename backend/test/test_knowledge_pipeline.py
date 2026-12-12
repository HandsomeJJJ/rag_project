"""从临时 Chroma 实际写入到检索和引用，所有向量均为离线测试桩。"""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from langchain_core.documents import Document

from core import config
from generation.citations import extract_citations
from infra.vector_store import VectorStoreService, _legacy_aliases
from ingestion.ingest_service import KnowledgeBaseService, prepare_document
from ingestion.rebuild import rebuild
from retrieval.hybrid_retriever import HybridRetrieverService
from retrieval.neighbor_expansion import expand_with_neighbors


def sample(source, body="第一条 甲\n第二条 乙", **kwargs):
    return Document(
        page_content=body,
        metadata={
            "source": source,
            "article_no": "第一条",
            "chunk_article_end": "第二条",
            **kwargs,
        },
    )


class TestLegalEvidence(unittest.TestCase):
    def test_no_leading_newline_and_subarticle(self):
        for prefix in ("", "第一编 总则\n第一章 范围\n", "　第一章 范围\n"):
            chunks, metas = prepare_document(
                prefix + "第一条 示例甲\n第一条之一 示例乙\n第二条 示例丙", "示例法.txt"
            )
            self.assertTrue(chunks[0].startswith("第一条 示例甲"))
            if prefix:
                self.assertEqual(metas[0]["chapter"], "第一章 范围")
            doc = Document(page_content=chunks[0], metadata=metas[0])
            refs = extract_citations("《示例法》第1条之一", [doc])
            self.assertEqual(refs["cited"][0]["preview"], "第一条之一 示例乙")

    def test_same_number_distinct_laws_and_multiple_articles_per_chunk(self):
        edu, labor = sample("Edu_Law.txt"), sample("Labor_Law.txt")
        for docs in ([edu, labor], [labor, edu]):
            answer = "《劳动法》第1条、第二条和《教育法》第一条"
            refs = extract_citations(answer, docs)["cited"]
            self.assertEqual([r["law_name"] for r in refs], ["劳动法", "劳动法", "教育法"])
            self.assertEqual(refs[1]["preview"], "第二条 乙")

    def test_ambiguity_wrong_law_and_incorrect_evidence_not_claimed(self):
        docs = [sample("Edu_Law.txt"), sample("Labor_Law.txt")]
        for answer in ("第一条", "《其他法》第一条", "[1]《劳动法》第一条", "《劳动法》第一条之一"):
            result = extract_citations(answer, docs)
            self.assertEqual(result["cited"], [])
            self.assertEqual(len(result["unresolved"]), 1)
        self.assertEqual(
            extract_citations("[2]《劳动法》第一条", docs)["cited"][0]["source"], "Labor_Law.txt"
        )

    def test_distinct_versions_need_evidence(self):
        docs = [sample("Edu_Law.txt", version=v) for v in ("new", "old")]
        self.assertFalse(extract_citations("《教育法》第一条", docs)["cited"])
        self.assertEqual(
            extract_citations("[2]《教育法》第一条", docs)["cited"][0]["version"], "old"
        )
        _, metrics = HybridRetrieverService(lambda *_: [], lambda: docs).retrieve_with_metrics(
            "《教育法》第一条"
        )
        self.assertEqual(metrics["retrieval_mode"], "hybrid")

    def test_unknown_law_and_reversed_evidence_marker_do_not_borrow_another_law(self):
        docs = [sample("Edu_Law.txt")]
        for answer in ("劳动合同法第一条", "《劳动法》[1]第一条", "[2]《教育法》[1]第一条"):
            result = extract_citations(answer, docs)
            self.assertFalse(result["cited"])
            self.assertTrue(result["unresolved"])
        self.assertEqual(
            extract_citations("《教育法》[1]第一条", docs)["cited"][0]["law_name"], "教育法"
        )

    def test_subarticle_and_equal_length_pieces(self):
        pieces = [sample("劳动法.txt", s * 600, article_piece=i) for i, s in [(2, "乙"), (1, "甲")]]
        self.assertEqual(expand_with_neighbors(pieces, pieces), list(reversed(pieces)))
        fail = Mock(side_effect=AssertionError("精确法条不需要向量"))
        service = HybridRetrieverService(fail, lambda: pieces)
        docs, metrics = service.retrieve_with_metrics("中华人民共和国劳动法第1条")
        self.assertEqual(metrics["retrieval_mode"], "exact")
        self.assertEqual(docs, list(reversed(pieces)))
        fail.assert_not_called()

    def test_exact_budget_keeps_whole_article_and_marks_partial_response(self):
        pieces = [
            sample("劳动法.txt", ch * 300, article_piece=i) for i, ch in [(1, "甲"), (2, "乙")]
        ]
        docs = pieces + [sample("劳动法.txt", "第二条 " + "丙" * 500)]
        service = HybridRetrieverService(lambda *_: [], lambda: docs)
        with patch.object(config, "evidence_max_chars", 700):
            hits, metrics = service.retrieve_with_metrics("《劳动法》第一条、第二条")
            self.assertEqual([d.page_content for d in hits], [d.page_content for d in pieces])
            self.assertTrue(metrics["evidence_truncated"])
            self.assertTrue(hits[-1].metadata["evidence_truncated"])
            self.assertNotIn("evidence_truncated", pieces[-1].metadata)
            self.assertFalse(service.retrieve_with_metrics("劳动法第一条")[1]["evidence_truncated"])

    def test_same_length_edit_invalidates_fallback_cache(self):
        docs = [sample("x", ch) for ch in "甲乙丙"]
        service = HybridRetrieverService(lambda *_: [], lambda: docs)
        service.retrieve("乙")
        docs[1] = sample("x", "丁")
        self.assertEqual({d.page_content for d in service.retrieve("丁")}, set("甲丁丙"))

    def test_bm25_survives_timeout_and_parallel_routes(self):
        docs = [sample("a.txt"), sample("b.txt")]
        block = threading.Event()
        service = HybridRetrieverService(lambda *_: block.wait(2), lambda: docs)
        try:
            with patch.object(config, "retrieval_timeout", 0.1):
                hits, metrics = service.retrieve_with_metrics("甲")
            self.assertEqual(len(hits), 2)
            self.assertEqual(metrics["vector_status"], "timeout")
            self.assertEqual(metrics["bm25_status"], "ok")
        finally:
            block.set()

    def test_rerank_status_after_failure(self):
        docs = [sample("a.txt"), sample("b.txt")]
        service = HybridRetrieverService(
            lambda *_: [], lambda: docs, rerank_fn=Mock(side_effect=TimeoutError)
        )
        service.rerank_fn.requires_api_key = False
        hits, metrics = service.retrieve_with_metrics("甲")
        self.assertTrue(metrics["rerank_attempted"])
        self.assertFalse(metrics["reranked"])
        self.assertEqual(len(hits), 2)

    def test_old_alias_requires_every_chunk_to_match(self):
        text = (Path(config.data_directory) / "Labor_Law.txt").read_text(encoding="utf-8")
        docs = [sample("paper.txt", t) for t in prepare_document(text, "paper.txt")[0]]
        self.assertEqual(_legacy_aliases(docs), {"paper.txt": "Labor_Law.txt"})
        self.assertFalse(_legacy_aliases(docs[:-1]))


class FakeEmbeddings:
    def __init__(self):
        self.embedded = 0

    def embed_documents(self, texts):
        self.embedded += len(texts)
        return [[0.2, 0.1] for _ in texts]

    def embed_query(self, text):
        return [0.2, 0.1]


class TestIndexIntegration(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(config, "persist_directory", str(self.root / "chroma")))
        stack.enter_context(patch.object(config, "retrieval_source_filter", ""))
        stack.enter_context(patch.object(config, "collection_name", "rag"))
        self.model = FakeEmbeddings()
        self.writer = KnowledgeBaseService(embedding=self.model)
        self.reader = VectorStoreService(self.model)
        self.service = HybridRetrieverService(
            self.reader.get_vector_docs,
            self.reader.get_all_documents,
            vector_store=self.reader,
            expand_neighbors=True,
        )

    def test_retry_does_not_expose_partial_or_duplicate(self):
        data = (Path(config.data_directory) / "Edu_Law.txt").read_text(encoding="utf-8")
        saved = self.writer.chroma.add_texts
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise TimeoutError("模拟超时")
            return saved(*args, **kwargs)

        with (
            patch.object(self.writer.chroma, "add_texts", side_effect=fail_second),
            self.assertRaises(TimeoutError),
        ):
            self.writer.upload_by_str(data, "Edu_Law.txt")
        self.assertEqual(len(self.writer.chroma.get()["ids"]), 10)
        self.assertFalse(self.service.retrieve("教育机会"))
        self.writer.upload_by_str(data, "Edu_Law.txt")
        self.assertEqual(len(self.writer.chroma.get()["ids"]), 21)
        self.assertEqual(self.model.embedded, 21)
        self.assertTrue(self.service.retrieve("教育机会"))

    def test_concurrent_upload_hot_reads_and_version_isolation(self):
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(lambda _: self.writer.upload_by_str("第一条 甲", "教育法.txt"), [1, 2])
            )
        self.assertCountEqual([r.split("]")[0] for r in results], ["[Success", "[Repeat"])
        self.assertEqual(self.model.embedded, 1)
        with patch.object(
            self.reader, "get_all_documents", wraps=self.reader.get_all_documents
        ) as read:
            for _ in range(2):
                hits, metrics = self.service.retrieve_with_metrics("甲")
                self.assertEqual(metrics["vector_status"], "ok")
                self.assertEqual([d.page_content for d in hits], ["第一条 甲"])
            self.assertEqual(read.call_count, 1)
            self.writer.upload_by_str("第一条 乙", "教育法.txt")
            self.assertEqual([h.page_content for h in self.service.retrieve("甲")], ["第一条 乙"])
            self.assertEqual(read.call_count, 2)
        self.assertEqual(len(self.writer.chroma.get()["ids"]), 2)
        self.assertEqual(
            [d.page_content for d in self.reader.get_vector_docs("乙", 10)], ["第一条 乙"]
        )

    def test_source_filter_applies_to_every_path(self):
        self.writer.upload_by_str("第一条 甲", "教育法.txt")
        self.writer.upload_by_str("第一条 乙", "劳动法.txt")
        self.assertEqual(len(self.service.retrieve("乙")), 2)
        with patch.object(config, "retrieval_source_filter", "教育法.txt"):
            # 过滤范围内缺少目标法时，不能拿另一部法律的同号条文作答。
            hits, metrics = self.service.retrieve_with_metrics("《劳动法》第一条")
            self.assertFalse(hits)
            self.assertEqual(metrics["evidence_issue"], "unknown_law")
            for query in ("乙", "《教育法》第一条"):
                self.assertEqual(
                    [d.metadata["source"] for d in self.service.retrieve(query)], ["教育法.txt"]
                )

    def test_rebuild_reuses_and_checks_separate_collection(self):
        text = "第一条 范围"
        self.writer.upload_by_str(text, "教育法.txt")
        (self.root / "教育法.txt").write_text(text, encoding="utf-8")
        with patch.object(config, "data_directory", str(self.root)):
            with self.assertRaises(ValueError):
                rebuild("rag", apply=True)
            with self.assertRaisesRegex(ValueError, "缺少向量"):
                rebuild("rag_v2", apply=True, reuse_only=True)
            rebuild("rag_v2", apply=True, reuse_from="rag", reuse_only=True)
        with patch.object(config, "collection_name", "rag_v2"):
            self.assertEqual(
                VectorStoreService(self.model).get_all_documents()[0].page_content, text
            )
