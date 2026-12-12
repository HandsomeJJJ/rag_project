"""同一份已发布快照支持法条定位、并行双路检索、精排和邻条扩展。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from functools import cached_property

from langchain_community.retrievers import BM25Retriever
from langchain_core.documents import Document

from core import config
from infra.vector_store import VectorStoreService
from retrieval.articles import article_offsets, article_slice, doc_identity, explicit_laws, law_of
from retrieval.lookup import LegalIndex, Source, source_of
from retrieval.neighbor_expansion import (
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
    # 单字保留短问召回，二元词提高专业词与连续短语的区分度。
    value = "".join(text.split())
    return list(value) + [value[i : i + 2] for i in range(len(value) - 1)]


# 只扩展关键词侧的口语同义表达。向量与精排仍用完整原问，避免改写改变用户事实。
_QUERY_TERMS = (
    (r"打工人|上班|职员|员工|工友|打工", "劳动者"),
    (r"老板|雇主|单位里", "用人单位"),
    (r"工钱|薪水|发薪|底薪", "工资"),
    (r"欠薪|拖欠工资|不发工资|扣工资", "工资支付 拖欠劳动报酬"),
    (r"加班|延长工时|超时工作", "延长工作时间 加班工资"),
    (r"开除|炒鱿鱼|解雇|辞退|裁员", "用人单位解除劳动合同"),
    (r"逼迫|逼着|被逼|强迫", "胁迫"),
    (r"打下手|帮凶", "辅助作用"),
    (r"每?周.*(?:歇|放假)|休几天", "每周休息"),
    (r"上学|读书", "入学"),
    (r"顶替|冒名", "冒名顶替"),
)


def _query_terms(query: str) -> list[str]:
    tokens = _char_tokenize(query)
    for pattern, terms in _QUERY_TERMS:
        if re.search(pattern, query):
            for term in terms.split():
                if term not in query:
                    tokens.extend(_char_tokenize(term))
    return tokens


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


_GENERAL_REQUEST = re.compile(
    r"^(?:请|麻烦|能否|帮我|给我|能不能|我想|一下|可以|你能|介绍|计算|制定|写|推荐|规划|解释|如何|怎样|怎么|有什么|常见|最近|哪里|有哪些)"
    r"|推荐|攻略|哪些值得|有什么好|有哪些好|教程|有多远"
)
_DOMAIN = re.compile(
    r"《|法律|违法|合法|犯法|法规|权利|权力|义务|责任|期限|条款|规定|许可|禁止|限制|应当|处罚|罪|仲裁|诉讼|起诉|维权|投诉|申诉|"
    r"合同|协议|赔偿|补偿|赔付|赔钱|侵权|纠纷|退费|退款|退货|专利|版权|著作权|商标|损失|欠款|债|借款|还钱|离婚|结婚|继承|监护|房产|租房|物业|"
    r"工时|加班|请假|休假|劳动|老板|单位|上班|员工|薪|工资|报酬|打工|辞退|辞职|学校|学生|教育|招生|入学|学费|上学|处分|保险|社保"
)


def _generic_mismatch(query, docs):
    """通用创作、推荐、科普请求只命中孤立短词时，不凭这些片段下结论。"""
    if not _GENERAL_REQUEST.search(query) or _DOMAIN.search(query) or explicit_laws(query):
        return False
    topic = re.sub(
        r"请|介绍|解释|推荐|一下|如何|什么|哪些|常见的|有什么|有哪些|怎么|帮我|给我|可以|能不能",
        " ",
        query,
    )
    anchors = {topic[i : i + 3] for i in range(len(topic) - 2) if topic[i : i + 3].isalnum()}
    return not any(word in d.page_content for d in docs for word in anchors)


def _select_hits(docs: list[Document]) -> list[Document]:
    """仅在精排分数已归一且明显分层时缩短候选尾部，至少保留两项。"""
    scores = [d.metadata.get("rerank_score") for d in docs]
    if scores and all(isinstance(s, (float, int)) and 0 <= s <= 1 for s in scores):
        if len(scores) >= 2 and max(scores) <= 0.01:
            return []
        for i in range(2, len(docs)):
            if scores[i] < 0.2 and scores[i - 1] - scores[i] >= 0.4:
                return docs[:i]
    return docs


def _corpus_fingerprint(docs: list[Document]) -> str:
    """仅用于未接入版本清单的自定义检索器。生产路径按清单版本失效。"""
    h = hashlib.sha256()
    for doc in docs:
        h.update(json.dumps([doc.page_content, doc.metadata], sort_keys=True, default=str).encode())
    return h.hexdigest()


@dataclass(frozen=True)
class _Snapshot:
    key: object
    docs: list[Document]
    by_id: dict[str, Document]
    bm25: BM25Retriever | None
    scope_index: dict
    legal: LegalIndex

    @property
    def names(self) -> set[str]:
        return self.legal.names

    def exact(self, query: str) -> list[Document]:
        return self.legal.lookup(query).docs

    def vector_documents(self, scope: set[Source] | None) -> dict[str, Document]:
        """同一个向量 ID 可在历史与已核对来源之间复用，返回本次选中的文档。"""
        if scope is None:
            return self.by_id

        def normalized(doc):
            return "".join(unicodedata.normalize("NFKC", doc.page_content).split())

        selected = {}
        for doc in self.docs:
            if source_of(doc) not in scope:
                continue
            if doc.id:
                selected[doc.id] = doc
                continue
            identifier = doc.metadata.get("vector_id")
            original = self.by_id.get(identifier)
            if (
                original is not None
                and doc.metadata.get("status") == "已核对来源"
                and law_of(doc) == law_of(original)
                and normalized(doc) == normalized(original)
            ):
                selected[identifier] = doc
        return selected

    @cached_property
    def clause_index(self):
        # 整块排序可能淹没同块中的短条文。补充通道按条评分，长条分片留给主检索路径。
        clauses = [
            article_slice(d, key)
            for d in self.docs
            if d.metadata.get("article_piece_total", 1) == 1
            for key in article_offsets(d)
        ]
        if not clauses:
            return None
        return BM25Retriever.from_documents(clauses, preprocess_func=_char_tokenize)

    def supplementary(self, query, scope, pool):
        if not self.clause_index:
            return []
        tokens = _query_terms(query)
        scores = self.clause_index.vectorizer.get_scores(tokens)
        used = {doc_identity(d) for d in pool}
        terms = {t for t in tokens if len(t) == 2 and t.isalnum()}
        remaining = config.evidence_max_chars - sum(len(d.page_content) for d in pool)
        additions = []
        rank = 0
        for idx in scores.argsort()[::-1]:
            doc = self.clause_index.docs[idx]
            if scope is not None and source_of(doc) not in scope:
                continue
            rank += 1
            if rank > self.bm25.k or scores[idx] <= 0:
                break
            if doc_identity(doc) in used or len(doc.page_content) > remaining:
                continue
            if not any(t in doc.page_content for t in terms):
                continue
            additions.append(doc)
            used.add(doc_identity(doc))
            remaining -= len(doc.page_content)
            if len(additions) >= 3:
                break
        return additions

    def keyword(self, query: str, scope: set[Source] | None) -> list[Document]:
        # 在限定法名时先过滤再取 TopK。BM25 默认会用零分候选补满结果。
        tokens = _query_terms(query)
        scores = self.bm25.vectorizer.get_scores(tokens)
        ranked = scores.argsort()[::-1]
        result = []
        # 全部由常见单字凑出的相关性很弱。仅关键词检索时，这些候选不能证明有依据。
        phrases = {word for word in tokens if len(word) > 1 and word.isalnum()}
        terms = {w for w in phrases if not re.search("[的了我你]", w)} or phrases or set(tokens)
        frequencies = self.bm25.vectorizer.doc_freqs
        seen = set()
        supported = False
        for index in ranked:
            doc = self.docs[index]
            if scope is not None and source_of(doc) not in scope:
                continue
            counts = frequencies[index]
            # 小语料中 IDF 可能非正，仍应保留确实出现的词。
            if len(tokens) > 1 and scores[index] <= 0 and terms.isdisjoint(counts):
                continue
            if not supported:
                # 长问题只与某个候选偶然重合一个孤立词组，不能认定找到相关依据。
                matched = terms.intersection(counts)
                if matched:
                    supported = (
                        len(terms) < 4
                        or len(self.docs) <= 2
                        or bool(seen.intersection(matched))
                        or sum(counts[w] for w in matched) >= 2
                    )
                    seen.update(matched)
            result.append(doc)
            if len(result) >= self.bm25.k:
                break
        return result if supported else []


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
    cache_ttl: float = 60.0
    cache_size: int = 128
    _cache: OrderedDict = field(default_factory=OrderedDict, init=False, repr=False)
    _snapshot: _Snapshot | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def bm25_built_on_count(self) -> int:
        return len(self._snapshot.docs) if self._snapshot else -1

    def snapshot(self) -> _Snapshot:
        """当前已发布的只读检索快照，原始文档与索引不能原地修改。"""
        return self._load_snapshot()

    def known_names(self) -> set[str]:
        return self.snapshot().names.copy()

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
            self._cache.clear()
            self._snapshot = _Snapshot(
                key,
                docs,
                {d.id: d for d in docs if d.id},
                bm25,
                build_scope_index(docs),
                LegalIndex(docs),
            )
            return self._snapshot

    def _recall(
        self, query: str, snapshot: _Snapshot, metrics: dict, scope: set[Source] | None
    ) -> list[Document]:
        jobs = {}
        by_id = snapshot.vector_documents(scope) if self.vector_store and self.vector_k else None
        if self.vector_k > 0 and (by_id is None or by_id):
            # 调用超时不代表 SDK 线程已退出。达到上限时直接依靠关键词召回，避免积压。
            if _VECTOR_SLOTS.acquire(blocking=False):
                try:
                    if self.vector_store:
                        jobs["vector"] = _VECTOR_POOL.submit(
                            self.vector_store.query_snapshot, query, self.vector_k, by_id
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
            jobs["bm25"] = _BM25_POOL.submit(snapshot.keyword, query, scope)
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
                hits = future.result()
                if scope:
                    hits = [d for d in hits if source_of(d) in scope]
                lists.append(hits)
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
            "cache_hit": False,
            "evidence_issue": "",
            "vector_status": "skipped",
            "bm25_status": "skipped",
            "evidence_truncated": False,
            "rerank_enabled": self.rerank_fn is not None,
            "rerank_attempted": False,
            "reranked": False,
        }
        lookup = snapshot.legal.lookup(query, exact=self.exact_lookup)
        metrics["evidence_issue"] = lookup.issue
        if lookup.docs or lookup.issue:
            if lookup.docs:
                metrics["retrieval_mode"] = "exact"
            metrics["evidence_truncated"] = lookup.issue == "truncated"
            return lookup.docs, metrics

        # 只缓存一次召回与精排的公开资料，不缓存问题、历史或生成内容。
        cache_key = hashlib.sha256(query.encode()).digest()
        use_cache = self.cache_size > 0 and self.cache_ttl > 0
        if use_cache:
            with self._lock:
                item = self._cache.get(cache_key) if self._snapshot is snapshot else None
                if item:
                    created, docs, details = item
                    if time.monotonic() - created < self.cache_ttl:
                        self._cache.move_to_end(cache_key)
                        return [d.model_copy(deep=True) for d in docs], {
                            **details,
                            "cache_hit": True,
                        }
                    del self._cache[cache_key]
        pool = self._recall(query, snapshot, metrics, lookup.scope)
        extra = []
        if self.expand_neighbors and pool and snapshot.bm25:
            try:
                extra = snapshot.supplementary(query, lookup.scope, pool[: self.final_k])
            except Exception as exc:
                logger.warning("条级补充不可用，保留主检索结果 (%s)", type(exc).__name__)
        metrics["supplementary_articles"] = len(extra)
        if self.rerank_fn and len(pool) > 1:
            metrics["rerank_attempted"] = not getattr(
                self.rerank_fn, "requires_api_key", False
            ) or bool(os.getenv("DASHSCOPE_API_KEY", "").strip())
            if metrics["rerank_attempted"]:
                try:
                    # 精排前给可能被长块淹没的短条文留出位置，不扩大候选数上限。
                    candidates = pool
                    if extra:
                        used = {doc_identity(d) for d in extra}
                        tail = [d for d in pool[self.final_k :] if doc_identity(d) not in used]
                        cap = max(self.final_k, self.candidate_k or 20)
                        candidates = (pool[: self.final_k] + extra + tail)[:cap]
                    pool = self.rerank_fn(query, candidates, self.final_k)
                    metrics["reranked"] = any("rerank_score" in d.metadata for d in pool)
                except Exception as exc:
                    logger.warning("精排失败，使用融合顺序 (%s)", type(exc).__name__)
        pool = _select_hits(pool[: self.final_k])
        if pool and not metrics["reranked"] and _generic_mismatch(query, pool):
            pool = []
        if self.expand_neighbors:
            if pool and extra and not metrics["reranked"]:
                pool.extend(extra)
            pool = expand_with_neighbors(
                pool,
                snapshot.docs,
                config.neighbor_articles_per_side,
                config.evidence_max_chars,
                index=snapshot.scope_index,
                relevance_order=True,
                related=snapshot.legal.references,
            )
        elif self.expansion_fn:
            try:
                pool = self.expansion_fn(pool)
            except Exception as exc:
                logger.warning("邻条扩展失败 (%s)", type(exc).__name__)
        if not pool:
            metrics["evidence_issue"] = "no_evidence"
        elif (
            use_cache
            and all(metrics[key] in {"ok", "skipped"} for key in ("bm25_status", "vector_status"))
            and (not self.rerank_fn or metrics["reranked"])
        ):
            with self._lock:
                if self._snapshot is snapshot:
                    self._cache[cache_key] = (
                        time.monotonic(),
                        [d.model_copy(deep=True) for d in pool],
                        metrics.copy(),
                    )
                    while len(self._cache) > self.cache_size:
                        self._cache.popitem(last=False)
        return pool, metrics

    def retrieve(self, query: str) -> list[Document]:
        return self.retrieve_with_metrics(query)[0]
