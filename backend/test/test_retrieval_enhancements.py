"""检索增强（精排 / 邻条扩展 / 引用溯源）的离线测试。

全部打桩，不发网络请求。
"""

import os
import sys
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from langchain_core.documents import Document

from core import config
from generation.citations import cited_articles, extract_citations
from retrieval import reranker
from retrieval.neighbor_expansion import cn_number_to_int, expand_with_neighbors


def doc(article, end, body, section="第一节", chapter="第二章", source="f.txt"):
    return Document(
        page_content=body,
        metadata={
            "source": source,
            "chapter": chapter,
            "section": section,
            "article_no": article,
            "chunk_article_end": end,
            "create_time": "2026-01-01 00:00:00",
        },
    )


class TestChineseNumerals(unittest.TestCase):
    def test_common_article_numbers(self):
        cases = {
            "一": 1,
            "十": 10,
            "十二": 12,
            "二十": 20,
            "二十五": 25,
            "一百": 100,
            "一百二十三": 123,
            "二百十三": 213,
            "一千零五": 1005,
            "30": 30,
            "": None,
            "甲": None,
        }
        for text, expected in cases.items():
            cleaned = text.replace("条", "")
            with self.subTest(text=text):
                self.assertEqual(cn_number_to_int(cleaned), expected)


class TestNeighborExpansion(unittest.TestCase):
    def setUp(self):
        self.corpus = [
            doc("第一条", "第三条", "AAA"),
            doc("第四条", "第六条", "BBB"),
            doc("第七条", "第九条", "CCC"),
            doc("第十条", "第十二条", "DDD", section="第二节"),
        ]

    def test_adds_both_sides_in_article_order(self):
        out = expand_with_neighbors([self.corpus[1]], self.corpus, 1, 4000)
        self.assertEqual([d.metadata["article_no"] for d in out], ["第一条", "第四条", "第七条"])
        flags = [bool(d.metadata.get("expanded")) for d in out]
        self.assertEqual(flags, [True, False, True])

    def test_does_not_cross_section(self):
        out = expand_with_neighbors([self.corpus[2]], self.corpus, 1, 4000)
        self.assertNotIn("第十条", [d.metadata["article_no"] for d in out])

    def test_respects_char_budget(self):
        # 命中块本身 3 字，预算再给 3 字则放不下任何邻条。
        out = expand_with_neighbors([self.corpus[1]], self.corpus, 1, max_total_chars=3)
        self.assertEqual([d.metadata["article_no"] for d in out], ["第四条"])

    def test_empty_hits(self):
        self.assertEqual(expand_with_neighbors([], self.corpus, 1, 4000), [])


class TestReranker(unittest.TestCase):
    def setUp(self):
        self.docs = [doc("第一条", "第一条", "A"), doc("第二条", "第二条", "B")]

    def test_no_api_key_keeps_rrf_order(self):
        with patch.dict(os.environ, {}, clear=True):
            out = reranker.rerank_documents("q", self.docs, 2)
        self.assertEqual([d.page_content for d in out], ["A", "B"])

    def test_reordered_by_relevance_score(self):
        payload = {
            "output": {
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.1},
                ]
            }
        }
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            with patch("retrieval.reranker.requests.post") as post:
                post.return_value.json.return_value = payload
                post.return_value.raise_for_status.return_value = None
                out = reranker.rerank_documents("q", self.docs, 2)
        self.assertEqual([d.page_content for d in out], ["B", "A"])
        self.assertIn("rerank_score", out[0].metadata)

    def test_http_failure_falls_back_to_original_order(self):
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            with patch("retrieval.reranker.requests.post", side_effect=RuntimeError("timeout")):
                out = reranker.rerank_documents("q", self.docs, 2)
        self.assertEqual([d.page_content for d in out], ["A", "B"])

    def test_unparsable_payload_falls_back(self):
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            with patch("retrieval.reranker.requests.post") as post:
                post.return_value.json.return_value = {"unexpected": True}
                post.return_value.raise_for_status.return_value = None
                out = reranker.rerank_documents("q", self.docs, 1)
        self.assertEqual([d.page_content for d in out], ["A"])

    def test_missing_indexes_are_appended_not_dropped(self):
        payload = {"results": [{"index": 0, "relevance_score": 0.5}]}
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            with patch("retrieval.reranker.requests.post") as post:
                post.return_value.json.return_value = payload
                post.return_value.raise_for_status.return_value = None
                out = reranker.rerank_documents("q", self.docs, 2)
        self.assertEqual(len(out), 2)

    def test_build_rerank_fn_respects_switch(self):
        original = config.rerank_enabled
        try:
            config.rerank_enabled = False
            self.assertIsNone(reranker.build_rerank_fn())
            config.rerank_enabled = True
            self.assertTrue(callable(reranker.build_rerank_fn()))
        finally:
            config.rerank_enabled = original


class TestCitations(unittest.TestCase):
    def setUp(self):
        self.docs = [
            doc("第五十八条", "第五十九条", "用人单位应当支付经济补偿"),
            doc("第六十条", "第六十二条", "经济补偿按工作年限计算"),
        ]

    def test_cited_articles_dedupes_and_keeps_order(self):
        self.assertEqual(
            cited_articles("依据第五十八条与第六十条，第五十八条再次出现"),
            ["第五十八条", "第六十条"],
        )

    def test_citation_matches_covering_range(self):
        payload = extract_citations("根据第六十条应当支付补偿。", self.docs)
        self.assertEqual([c["article"] for c in payload["cited"]], ["第六十条"])
        self.assertEqual(payload["cited"][0]["evidence_index"], 2)

    def test_uncited_evidence_still_listed_as_reference(self):
        payload = extract_citations("没有引用任何条文。", self.docs)
        self.assertEqual(payload["cited"], [])
        self.assertEqual(len(payload["references"]), 2)
        self.assertFalse(any(ref["cited"] for ref in payload["references"]))

    def test_no_evidence_returns_empty_structure(self):
        self.assertEqual(extract_citations("x", []), {"cited": [], "references": []})


if __name__ == "__main__":
    unittest.main()
