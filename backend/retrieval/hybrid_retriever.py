"""同一份已发布快照支持法条定位、并行双路检索、精排和邻条扩展。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from langchain_community.retrievers import BM25Retriever
from langchain_core.documents import Document

from core import config
from infra.vector_store import VectorStoreService
from retrieval.articles import article_offsets, doc_identity, law_of, mentions
from retrieval.neighbor_expansion import (
    article_order,
    build_scope_index,
    expand_with_neighbors,
)

logger = logging.getLogger(__name__)
# 独立执行器，向量提供商卡住时 BM25 仍能返回。不复用外层异步包装所用的线程池。
_VECTOR_WORKERS = max(1, config.rag_max_concurrency)
_VECTOR_POOL = ThreadPoolExecutor(max_workers=_VECTOR_WORKERS, thread_name_prefix="vector")
_VECTOR_SLOTS = threading.BoundedSemaphore(_VECTOR_WORKERS)
_BM25_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bm25")


def _char_tokenize(text: str) -> list[str]:
    return [c for c in text if not c.isspace()]


def rrf_fuse(ranked_lists: list[list[Document]], top_k: int, rrf_k: int = 60) -> list[Document]:
    scores, docs = {}, {}
    for ranked in ranked_lists:
        seen = set()
        for rank, doc in enumerate(ranked, start=1):
            key = doc_identity(doc)
            if key not in seen:
                scores[key] = scores.get(key, 0.0) + 1.0 / (rrf_k + rank)
                docs[key] = doc
                seen.add(key)
    keys = sorted(scores, key=scores.get, reverse=True)
    return [docs[key] for key in keys[: max(0, top_k)]]


def _corpus_fingerprint(docs: list[Document]) -> str:
    """仅用于未接入版本清单的自定义检索器。生产路径按清单版本失效。"""
    h = hashlib.sha256()
    for doc in docs:
        h.update(json.dumps([doc.page_content, doc.metadata], sort_keys=True, default=str).encode())
    return h.hexdigest()


def _mark_truncated(docs: list[Document]) -> list[Document]:
    if docs:
        last = docs[-1]
        docs[-1] = last.model_copy(
            update={"metadata": {**last.metadata, "evidence_truncated": True}}
        )
    return docs


@dataclass(frozen=True)
class _Snapshot:
    key: object
    docs: list[Document]
    by_id: dict[str, Document]
    bm25: BM25Retriever | None
    scope_index: dict
    articles: dict
    names: set[str]

    def exact(self, query: str) -> list[Document]:
        targets = mentions(query, self.names)
        selected = {}
        remaining = config.evidence_max_chars
        for target in targets:
            matched = self.articles.get((target.law, target.key), [])
            # 无法确认法名、同名多个版本或条号未入库时走混合召回。
            if (
                not target.law
                or len({(d.metadata.get("source"), d.metadata.get("version")) for d in matched})
                != 1
            ):
                return []
            # 按条保留全部分片。后续整条放不下时停止，首条自身超限才按分片截断。
            group = [
                d for d in sorted(matched, key=article_order) if doc_identity(d) not in selected
            ]
            if selected and sum(len(d.page_content) for d in group) > remaining:
                return _mark_truncated(list(selected.values()))
            for doc in group:
                if len(doc.page_content) > remaining:
                    if not selected:
                        selected[doc_identity(doc)] = doc.model_copy(
                            update={"page_content": doc.page_content[:remaining]}
                        )
                    return _mark_truncated(list(selected.values()))
                selected[doc_identity(doc)] = doc
                remaining -= len(doc.page_content)
        return list(selected.values())


@dataclass
class HybridRetrieverService:
    get_vector_docs: Callable[[str, int], list[Document]]
    get_all_docs: Callable[[], list[Document]]
    vector_k: int = 20
    bm25_k: int = 20
    final_k: int = 6
    rrf_k: int = 60
    candidate_k: int = 0
    rerank_fn: Callable[[str, list[Document], int], list[Document]] | None = None
    expansion_fn: Callable[[list[Document]], list[Document]] | None = None
    vector_store: VectorStoreService | None = None
    expand_neighbors: bool = False
    exact_lookup: bool = True
    _snapshot: _Snapshot | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def bm25_built_on_count(self) -> int:
        return len(self._snapshot.docs) if self._snapshot else -1

    def _load_snapshot(self) -> _Snapshot:
        with self._lock:
            if self.vector_store:
                key = self.vector_store.snapshot_key()
                if self._snapshot and self._snapshot.key == key:
                    return self._snapshot
                docs = self.vector_store.get_all_documents(key)
            else:
                docs = list(self.get_all_docs())
                key = _corpus_fingerprint(docs)
                if self._snapshot and self._snapshot.key == key:
                    return self._snapshot

            bm25 = None
            if docs and self.bm25_k:
                try:
                    bm25 = BM25Retriever.from_documents(docs, preprocess_func=_char_tokenize)
                    bm25.k = self.bm25_k
                except Exception:
                    logger.warning("BM25 索引不可用，仅使用其他路径")
            articles, names = {}, set()
            for doc in docs:
                name = law_of(doc)
                names.add(name)
                for number in article_offsets(doc):
                    articles.setdefault((name, number), []).append(doc)
            self._snapshot = _Snapshot(
                key,
                docs,
                {d.id: d for d in docs if d.id},
                bm25,
                build_scope_index(docs),
                articles,
                names,
            )
            return self._snapshot

    def _recall(self, query: str, snapshot: _Snapshot, metrics: dict) -> list[Document]:
        jobs = {}
        if self.vector_k > 0:
            # 调用超时不代表 SDK 线程已退出。达到上限时直接依靠关键词召回，避免积压。
            if _VECTOR_SLOTS.acquire(blocking=False):
                try:
                    if self.vector_store:
                        jobs["vector"] = _VECTOR_POOL.submit(
                            self.vector_store.query_snapshot, query, self.vector_k, snapshot.by_id
                        )
                    else:
                        jobs["vector"] = _VECTOR_POOL.submit(
                            self.get_vector_docs, query, self.vector_k
                        )
                except RuntimeError:
                    _VECTOR_SLOTS.release()
                    metrics["vector_status"] = "failed"
                else:
                    jobs["vector"].add_done_callback(lambda _: _VECTOR_SLOTS.release())
            else:
                metrics["vector_status"] = "busy"
        if snapshot.bm25:
            jobs["bm25"] = _BM25_POOL.submit(snapshot.bm25.invoke, query)
        elif self.bm25_k and snapshot.docs:
            metrics["bm25_status"] = "failed"

        done, _ = wait(jobs.values(), timeout=max(0.01, config.retrieval_timeout))
        lists = []
        for route, future in jobs.items():
            if future not in done:
                future.cancel()
                metrics[f"{route}_status"] = "timeout"
                continue
            try:
                lists.append(future.result())
                metrics[f"{route}_status"] = "ok"
            except Exception as exc:
                metrics[f"{route}_status"] = "failed"
                logger.warning("%s 召回失败 (%s)", route, type(exc).__name__)
        k = max(self.final_k, self.candidate_k or 20) if self.rerank_fn else self.final_k
        return rrf_fuse(lists, top_k=k, rrf_k=self.rrf_k)

    def retrieve_with_metrics(self, query: str) -> tuple[list[Document], dict]:
        snapshot = self._load_snapshot()
        metrics = {
            "retrieval_mode": "hybrid",
            "vector_status": "skipped",
            "bm25_status": "skipped",
            "evidence_truncated": False,
            "rerank_enabled": self.rerank_fn is not None,
            "rerank_attempted": False,
            "reranked": False,
        }
        exact = snapshot.exact(query) if self.exact_lookup else []
        if exact:
            metrics["retrieval_mode"] = "exact"
            metrics["evidence_truncated"] = bool(exact[-1].metadata.get("evidence_truncated"))
            return exact, metrics

        pool = self._recall(query, snapshot, metrics)
        if self.rerank_fn and len(pool) > 1:
            metrics["rerank_attempted"] = not getattr(
                self.rerank_fn, "requires_api_key", False
            ) or bool(os.getenv("DASHSCOPE_API_KEY", "").strip())
            if metrics["rerank_attempted"]:
                try:
                    pool = self.rerank_fn(query, pool, self.final_k)
                    metrics["reranked"] = any("rerank_score" in d.metadata for d in pool)
                except Exception as exc:
                    logger.warning("精排失败，使用融合顺序 (%s)", type(exc).__name__)
        pool = pool[: self.final_k]
        if self.expand_neighbors:
            pool = expand_with_neighbors(
                pool,
                snapshot.docs,
                config.neighbor_articles_per_side,
                config.evidence_max_chars,
                index=snapshot.scope_index,
            )
        elif self.expansion_fn:
            try:
                pool = self.expansion_fn(pool)
            except Exception as exc:
                logger.warning("邻条扩展失败 (%s)", type(exc).__name__)
        return pool, metrics

    def retrieve(self, query: str) -> list[Document]:
        return self.retrieve_with_metrics(query)[0]
