"""法条序号解析与邻条上下文扩展。

动机：混合召回可能只命中"第二十五条"而漏掉紧跟着的量刑款，模型看到半条链条。
分块时已经写入了 `article_no`（本 chunk 首条）与 `chunk_article_end`（本 chunk 末条），
所以可以在**不重新检索**的前提下，按同 (source, chapter, section) 作用域补齐相邻条文。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from langchain_core.documents import Document

from retrieval.articles import article_key, article_offsets, article_slice, doc_identity, law_of
from retrieval.articles import cn_number_to_int as cn_number_to_int

_SECTION_KEYS = ("source", "version", "part", "chapter", "section")


def scope_key(doc: Document) -> tuple[str, ...]:
    return (law_of(doc), *(str(doc.metadata.get(field, "")) for field in _SECTION_KEYS))


def article_number(doc: Document, key: str) -> int | None:
    parsed = article_key(doc.metadata.get(key, ""))
    return parsed[0] if parsed else None


def article_order(doc: Document) -> tuple:
    number = article_key(doc.metadata.get("article_no", ""))
    return scope_key(doc), number is None, number, int(doc.metadata.get("article_piece", 1))


def build_scope_index(corpus: Iterable[Document]) -> dict[tuple, list[Document]]:
    """按 (source, chapter, section) 分组并按首条号排序；条号不可解析的排在尾部。"""
    grouped: dict[tuple, list[Document]] = {}
    for doc in corpus:
        grouped.setdefault(scope_key(doc), []).append(doc)
    for docs in grouped.values():
        docs.sort(key=article_order)
    return grouped


def expand_with_neighbors(
    hits: list[Document],
    corpus: Iterable[Document],
    articles_per_side: int = 1,
    max_total_chars: int = 4000,
    *,
    index: dict[tuple, list[Document]] | None = None,
    relevance_order: bool = False,
    related: Callable[[Document], Iterable[Document]] | None = None,
) -> list[Document]:
    """先补原文明确引用的条，再按预算补相邻条。可保留主命中的精排顺序。"""
    if not hits:
        return []

    grouped = index if index is not None else build_scope_index(corpus)
    selected: dict[str, Document] = {}
    for doc in hits:
        selected[doc_identity(doc)] = doc

    used_chars = sum(len(doc.page_content) for doc in selected.values())

    def include(doc: Document, relation: str):
        nonlocal used_chars
        identity = doc_identity(doc)
        if identity in selected or used_chars + len(doc.page_content) > max_total_chars:
            return
        selected[identity] = doc.model_copy(
            update={"metadata": {**doc.metadata, "expanded": True, "relation": relation}}
        )
        used_chars += len(doc.page_content)

    if related:
        for hit in hits:
            for reference in related(hit):
                include(reference, "条文引用")

    per_side = max(0, int(articles_per_side))

    for doc in hits:
        scope = scope_key(doc)
        siblings = grouped.get(scope) or []
        if len(siblings) <= 1:
            continue
        try:
            pos = next(
                i for i, item in enumerate(siblings) if doc_identity(item) == doc_identity(doc)
            )
        except StopIteration:
            continue

        # 前向：紧邻的上一个 chunk；后向：紧邻的下一个 chunk。
        for offset in range(-per_side, per_side + 1):
            if offset == 0:
                continue
            target = pos + offset
            if target < 0 or target >= len(siblings):
                continue
            neighbor = siblings[target]
            offsets = article_offsets(neighbor)
            if offsets and relevance_order:
                # 同块可能有数条；邻接只补边界一条，避免挤掉其他主命中。
                neighbor = article_slice(neighbor, min(offsets) if offset > 0 else max(offsets))
            include(neighbor, "相邻条文")

    return (
        list(selected.values()) if relevance_order else sorted(selected.values(), key=article_order)
    )
