"""检索质量回归。使用内存语料和模型桩，不读取会话或访问模型服务。"""

import unittest
from unittest.mock import Mock, patch

from langchain_core.documents import Document

from core import config
from generation.citations import extract_citations
from retrieval.articles import article_offsets, explicit_laws, law_of, normalize_ranges
from retrieval.hybrid_retriever import HybridRetrieverService, _char_tokenize
from retrieval.reranker import _parse_results


def part(body="第一条 入学条件", law="教育法", version="v1", **fields):
    return Document(
        page_content=body,
        metadata={
            "source": f"{law}.txt",
            "law_name": law,
            "version": version,
            "article_no": body.split()[0],
            **fields,
        },
    )


class TestReferenceLookup(unittest.TestCase):
    def setUp(self):
        self.docs = [
            part("第一条 范围\n第一条之一 例外\n第二条 原则", chunk_id="a"),
            part("第三条 条件\n第四条 程序", chunk_id="b"),
            part("第五条 条件", chunk_id="c"),
            part("第一条 工作", law="劳动法"),
        ]
        self.vector = Mock(return_value=self.docs)
        self.service = HybridRetrieverService(self.vector, lambda: self.docs)

    def test_unavailable_law_cannot_borrow_suffix_or_citation(self):
        for name in ("义务教育法", "中华人民共和国义务教育法", "高等教育法", "其他教育法"):
            for query in (f"{name}第1条", f"请问{name}有哪些规定？"):
                with self.subTest(query=query):
                    hits, metrics = self.service.retrieve_with_metrics(query)
                    self.assertFalse(hits)
                    self.assertEqual(metrics["evidence_issue"], "unknown_law")
            refs = extract_citations(f"[1]{name}第一条", self.docs)
            self.assertFalse(refs["cited"])
            self.assertTrue(refs["unresolved"])
        self.vector.assert_not_called()

    def test_longest_law_name_wins_when_both_are_available(self):
        self.docs.append(part("第一条 人员", law="义务教育法"))
        for q in ("请问义务教育法第1条", "中华人民共和国义务教育法第一条", "《义务教育法》第一条"):
            self.assertEqual([d.page_content for d in self.service.retrieve(q)], ["第一条 人员"])
        self.assertEqual(explicit_laws("请对比教育法和义务教育法"), ["教育法", "义务教育法"])

    def test_formal_alias_and_article_number_are_preserved(self):
        law = "劳动争议司法解释（二）"
        self.docs.append(part(law=law))
        full = "最高人民法院关于审理劳动争议案件适用法律问题的解释（二）"
        for query in (f"《{full}》第1条", "劳动争议司法解释(二)第一条", "劳动争议司法解释二第1条"):
            hits = self.service.retrieve(query)
            self.assertEqual([law_of(d) for d in hits], [law])
            self.assertEqual(extract_citations("[1]" + query, hits)["cited"][0]["law_name"], law)

    def test_single_article_never_includes_sibling_and_keeps_origin(self):
        (doc,) = self.service.retrieve("教育法第2条")
        self.assertEqual("第二条 原则", doc.page_content)
        self.assertEqual(doc.metadata["article_no"], doc.metadata["chunk_article_end"])
        self.assertEqual("a", doc.metadata["chunk_id"])
        self.assertIn("第一条", self.docs[0].page_content)

    def test_ranges_include_subarticles_and_multiple_articles_from_same_chunk(self):
        self.assertEqual(normalize_ranges("第1至5条呢？"), "第1条至第5条呢？")
        for suffix in ("第1至5条", "第一条到第五条", "第1条～5条", "第1-5条", "第1条至第5条"):
            hits, metrics = self.service.retrieve_with_metrics("教育法" + suffix)
            self.assertEqual(metrics["retrieval_mode"], "exact")
            self.assertEqual(
                [next(iter(article_offsets(d))) for d in hits],
                [(1, 0), (1, 1), (2, 0), (3, 0), (4, 0), (5, 0)],
            )
        self.vector.assert_not_called()

    def test_abbreviated_list_keeps_order_and_does_not_expand_to_interval(self):
        for query in ("第1、2、5条", "第1条、2条、5条", "第一、二、第五条"):
            with self.subTest(query=query):
                hits = self.service.retrieve("教育法" + query)
                self.assertEqual(
                    [d.metadata["article_no"] for d in hits], ["第一条", "第二条", "第五条"]
                )
        self.assertEqual(normalize_ranges("第一条、第二款"), "第一条、第二款")
        self.assertFalse(self.service.retrieve("教育法第1、0、5条"))

    def test_gaps_invalid_ranges_ambiguity_and_malformed_numbers(self):
        self.docs.pop(1)
        for query, reason in (
            ("《教育法》第2条至第5条", "missing_article"),
            ("《教育法》第0条", "missing_article"),
            ("《教育法》第999999999999999999条", "missing_article"),
            ("《教育法》第1条至第999999999999条", "missing_article"),
            ("《教育法》第2条至第1条", "invalid_range"),
            ("《教育法》第1条至《劳动法》第1条", "invalid_range"),
            ("那第1条呢？", "ambiguous_law"),
        ):
            with self.subTest(query=query):
                docs, metrics = self.service.retrieve_with_metrics(query)
                self.assertFalse(docs)
                self.assertEqual(metrics["evidence_issue"], reason)
        self.vector.assert_not_called()

    def test_budget_marks_gap_without_mutating_snapshot(self):
        with patch.object(config, "evidence_max_chars", len("第一条 范围")):
            hits, metrics = self.service.retrieve_with_metrics("教育法第1条至第5条")
            self.assertEqual([d.page_content for d in hits], ["第一条 范围"])
            self.assertTrue(metrics["evidence_truncated"])
            self.assertEqual(metrics["evidence_issue"], "truncated")
            self.assertTrue(hits[0].metadata["evidence_truncated"])
        self.assertNotIn("evidence_truncated", self.docs[0].metadata)

    def test_incomplete_article_pieces_are_not_presented_as_whole(self):
        self.docs.append(part("第六条 第一段", article_piece=1, article_piece_total=2))
        hits, metrics = self.service.retrieve_with_metrics("教育法第六条")
        self.assertFalse(hits)
        self.assertEqual(metrics["evidence_issue"], "missing_article")


class TestVersionScope(unittest.TestCase):
    def setUp(self):
        self.old = part(version="v1", revision_date="2002-01-01", status="历史版本")
        self.new = part(version="v2", revision_date="2020-01-01", status="已核对来源")
        self.docs = [self.old, self.new]
        self.service = HybridRetrieverService(lambda *_: self.docs, lambda: self.docs)

    def test_current_and_named_historical_version_apply_to_all_routes(self):
        for query in ("教育法第1条", "《教育法》有哪些入学条件", "入学条件"):
            self.assertEqual(self.service.retrieve(query), [self.new])
        for query in ("2002年版教育法第1条", "《教育法》2002年版的入学条件", "2002年版入学条件"):
            self.assertEqual(self.service.retrieve(query), [self.old])
        self.assertFalse(self.service.retrieve("《教育法》2015年版第1条"))

    def test_do_not_guess_when_same_title_has_multiple_verified_versions(self):
        self.old.metadata["status"] = "已核对来源"
        for query in ("教育法第一条", "教育法有哪些入学条件", "入学条件"):
            hits, metrics = self.service.retrieve_with_metrics(query)
            self.assertFalse(hits)
            self.assertEqual(metrics["evidence_issue"], "ambiguous_version")

    def test_only_equal_verified_content_can_reuse_vector_in_selected_version(self):
        self.old.id = "local-id"
        self.new.metadata["vector_id"] = "local-id"
        store = Mock()
        store.snapshot_key.return_value = ("snapshot",)
        store.get_all_documents.return_value = self.docs
        store.query_snapshot.side_effect = lambda q, k, by_id: list(by_id.values())
        service = HybridRetrieverService(
            store.get_vector_docs, store.get_all_documents, vector_store=store, bm25_k=0
        )
        self.assertEqual(service.retrieve("入学条件"), [self.new])
        self.assertEqual(service.retrieve("2002年版教育法的入学条件"), [self.old])
        self.new.page_content = "第一条 另一份内容"
        store.snapshot_key.return_value = ("changed",)
        self.assertFalse(service.retrieve("入学条件"))
        self.assertEqual(store.query_snapshot.call_count, 2)

    def test_scoped_keyword_retrieval_filters_before_top_k(self):
        docs = [part("第1条 入学条件", law="甲法"), part("第1条 入学条件 入学条件", law="乙法")]
        service = HybridRetrieverService(lambda *_: [], lambda: docs, vector_k=0, bm25_k=1)
        self.assertEqual(service.retrieve("甲法的入学条件"), [docs[0]])


class TestSemanticRetrieval(unittest.TestCase):
    def setUp(self):
        self.docs = [
            part("第一条 劳动者的工资"),
            part("第二条 依照本法第四条确定工资"),
            part("第三条 其他事项"),
            part("第四条 工资支付\n第五条 合同", chapter="另一章"),
        ]

    def test_keyword_support_and_expansion_only_touch_keyword_side(self):
        self.assertEqual(_char_tokenize("工 资"), ["工", "资", "工资"])
        vector = Mock(return_value=[])
        service = HybridRetrieverService(vector, lambda: self.docs)
        self.assertTrue(service.retrieve("工钱如何支付？"))
        vector.assert_called_once_with("工钱如何支付？", 20)
        for q in ("xyzabc", "明天的气温是多少", "帮我找个好玩的合同比拼游戏"):
            hits, metrics = service.retrieve_with_metrics(q)
            self.assertFalse(hits)
            self.assertEqual(metrics["evidence_issue"], "no_evidence")

    def test_rerank_order_and_cross_reference_precede_adjacent_articles(self):
        def rank(query, pool, limit):
            return [self.docs[1]]

        service = HybridRetrieverService(
            lambda *_: self.docs, lambda: self.docs, rerank_fn=rank, expand_neighbors=True
        )
        hits = service.retrieve("工资")
        self.assertEqual(hits[0], self.docs[1])
        self.assertEqual(hits[1].metadata["relation"], "条文引用")
        self.assertEqual(hits[1].page_content, "第四条 工资支付")
        self.assertNotIn("expanded", self.docs[3].metadata)

    def test_zero_confidence_reranking_and_score_gap(self):
        def rank(query, pool, limit):
            scores = (0, 0, 0, 0) if query == "天气" else (0.94, 0.8, 0.02, 0)
            return [
                d.model_copy(update={"metadata": {**d.metadata, "rerank_score": score}})
                for d, score in zip(pool, scores)
            ]

        service = HybridRetrieverService(lambda *_: self.docs, lambda: self.docs, rerank_fn=rank)
        self.assertFalse(service.retrieve("天气"))
        self.assertEqual(len(service.retrieve("工资")), 2)
        invalid = {"results": [{"index": 0}, {"index": 1, "score": "NaN"}]}
        self.assertEqual(_parse_results(invalid, 2), [])

    def test_success_cache_copies_results_expires_and_invalidates_on_publish(self):
        vector = Mock(return_value=self.docs)
        service = HybridRetrieverService(vector, lambda: self.docs, cache_size=1)
        original, metrics = service.retrieve_with_metrics("工资")
        self.assertFalse(metrics["cache_hit"])
        cached, metrics = service.retrieve_with_metrics("工资")
        self.assertTrue(metrics["cache_hit"])
        self.assertEqual(cached, original)
        cached[0].metadata["changed"] = True
        self.assertNotIn("changed", service.retrieve("工资")[0].metadata)
        self.assertEqual(vector.call_count, 1)
        self.docs.append(part("第六条 其他"))
        self.assertFalse(service.retrieve_with_metrics("工资")[1]["cache_hit"])
        service.retrieve("其他")
        self.assertFalse(service.retrieve_with_metrics("工资")[1]["cache_hit"])
        service.cache_ttl = 0
        self.assertFalse(service.retrieve_with_metrics("工资")[1]["cache_hit"])

    def test_degraded_retrieval_does_not_poison_cache(self):
        vector = Mock(side_effect=[TimeoutError(), self.docs])
        service = HybridRetrieverService(vector, lambda: self.docs)
        self.assertEqual(service.retrieve_with_metrics("工资")[1]["vector_status"], "failed")
        self.assertEqual(service.retrieve_with_metrics("工资")[1]["vector_status"], "ok")
        self.assertEqual(vector.call_count, 2)
