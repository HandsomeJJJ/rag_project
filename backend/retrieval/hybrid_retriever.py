from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from langchain_core.documents import Document
from langchain_community.retrievers import BM25Retriever


def _char_tokenize(text: str) -> list[str]:
    """使用字符级分词，避免额外依赖。"""
    return [c for c in text if not c.isspace()]

# 生成文档唯一键，基于 metadata 和内容前 120 字符的 hash。
def _doc_key(doc: Document) -> str:
    md = doc.metadata or {}
    return "|".join(
        [
            str(md.get("source", "")),
            str(md.get("chapter", "")),
            str(md.get("article_no", "")),
            str(md.get("chunk_article_end", "")),
            str(hash(doc.page_content[:120])),
        ]
    )

# RRF 融合算法实现，输入多个 ranked list，输出融合后的 top_k 文档列表。
def rrf_fuse(
    ranked_lists: list[list[Document]],
    top_k: int,
    rrf_k: int = 60,
) -> list[Document]:
    """Reciprocal Rank Fusion。

    score(d) = Σ 1 / (rrf_k + rank_i(d))
    """
    score_map: dict[str, float] = {}
    doc_map: dict[str, Document] = {}

    for docs in ranked_lists:
        for idx, doc in enumerate(docs, start=1):
            key = _doc_key(doc)
            doc_map[key] = doc
            score_map[key] = score_map.get(key, 0.0) + 1.0 / (rrf_k + idx)

    ranked_keys = sorted(score_map.keys(), key=lambda k: score_map[k], reverse=True)
    return [doc_map[k] for k in ranked_keys[:top_k]][:max(0, top_k)]


def _corpus_fingerprint(all_docs: list[Document]) -> str:
    """索引失效指纹：条数 + 内容总量 + 最新入库时间 + 首尾条号。

    只用条数会让"删一条加一条"读到旧索引；这里加内容与时间维度做补偿。
    """
    if not all_docs:
        return "empty"
    total_chars = sum(len(doc.page_content) for doc in all_docs)
    latest_create = max(
        (str((doc.metadata or {}).get("create_time", "")) for doc in all_docs), default=""
    )
    first_key = _doc_key(all_docs[0])
    last_key = _doc_key(all_docs[-1])
    return f"{len(all_docs)}:{total_chars}:{latest_create}:{first_key[-8:]}:{last_key[-8:]}"

# 混合召回服务，结合向量检索和 BM25 检索，最终通过 RRF 融合结果。
@dataclass
class HybridRetrieverService:
    """混合召回：向量并行 BM25，RRF 融合，可选精排与邻条扩展。"""

    get_vector_docs: Callable[[str, int], list[Document]]
    get_all_docs: Callable[[], list[Document]]
    vector_k: int = 20
    bm25_k: int = 20
    final_k: int = 6
    rrf_k: int = 60
    candidate_k: int = 0  # 送入精排的候选池大小；0 表示等于 final_k
    rerank_fn: Callable[[str, list[Document], int], list[Document]] | None = None
    expansion_fn: Callable[[list[Document]], list[Document]] | None = None

    _bm25_retriever: BM25Retriever | None = None
    _bm25_fingerprint: str = field(default="", repr=False)
    _cached_count: int = field(default=-1, repr=False)

    @property
    def bm25_built_on_count(self) -> int:
        """当前倒排索引对应的文档条数（用于测试与调试）。"""
        return self._cached_count

# 索引只在"内容指纹"变化时重建；条数只是指纹的一个维度。
    def _ensure_bm25(self):
        all_docs = self.get_all_docs()
        count = len(all_docs)
        if count == 0:
            self._bm25_retriever = None
            self._bm25_fingerprint = "empty"
            self._cached_count = 0
            return

        fingerprint = _corpus_fingerprint(all_docs)
        if self._bm25_retriever is not None and self._bm25_fingerprint == fingerprint:
            return

        retriever = BM25Retriever.from_documents(all_docs, preprocess_func=_char_tokenize)
        retriever.k = self.bm25_k
        self._bm25_retriever = retriever
        self._bm25_fingerprint = fingerprint
        self._cached_count = count

    def _pool_size(self) -> int:
        if self.candidate_k and self.candidate_k > self.final_k:
            return self.candidate_k
        return self.final_k if self.rerank_fn is None else max(self.final_k, 20)

# 召回接口：双路召回 → RRF 融合 → 可选精排 → 可选邻条扩展。
    def retrieve(self, query: str) -> list[Document]:
        vector_docs = self.get_vector_docs(query, self.vector_k)

        self._ensure_bm25()
        bm25_docs = []
        if self._bm25_retriever is not None:
            bm25_docs = self._bm25_retriever.invoke(query)

        if not vector_docs and not bm25_docs:
            return []

        pool = rrf_fuse([vector_docs, bm25_docs], top_k=self._pool_size(), rrf_k=self.rrf_k)

        if self.rerank_fn is not None and len(pool) > 1:
            try:
                pool = self.rerank_fn(query, pool, self.final_k)
            except Exception as exc:  # 精排异常不影响可用性
                print(f"[RETRIEVAL] 精排异常，使用 RRF 顺序: {type(exc).__name__}: {exc}")
                pool = pool[: self.final_k]
        else:
            pool = pool[: self.final_k]

        if self.expansion_fn is not None:
            try:
                pool = self.expansion_fn(pool)
            except Exception as exc:
                print(f"[RETRIEVAL] 邻条扩展异常，跳过: {type(exc).__name__}: {exc}")

        return pool
