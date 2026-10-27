"""法条序号解析与邻条上下文扩展。

动机：混合召回可能只命中"第二十五条"而漏掉紧跟着的量刑款，模型看到半条链条。
分块时已经写入了 `article_no`（本 chunk 首条）与 `chunk_article_end`（本 chunk 末条），
所以可以在**不重新检索**的前提下，按同 (source, chapter, section) 作用域补齐相邻条文。
"""

from __future__ import annotations

import re
from typing import Iterable

from langchain_core.documents import Document

CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}
CN_MULTIPLIERS = {"十": 10, "百": 100, "千": 1000}

ARTICLE_NUMBER_PATTERN = re.compile(r"第([一二三四五六七八九十百千零〇0-9]+)条")

_SECTION_KEYS = ("source", "chapter", "section")


def cn_number_to_int(text: str) -> int | None:
    """把中文数字（含混合阿拉伯数字）转成整数，无法解析返回 None。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)

    total = 0
    current = 0
    seen_any = False
    for ch in raw:
        if ch in CN_DIGITS:
            current = CN_DIGITS[ch]
            seen_any = True
        elif ch in CN_MULTIPLIERS:
            unit = CN_MULTIPLIERS[ch]
            # "十五" => 1*10；"二十" => 2*10
            total += (current if current else 1) * unit
            current = 0
            seen_any = True
        else:
            return None
    if not seen_any:
        return None
    return total + current


def article_number(doc: Document, key: str) -> int | None:
    match = ARTICLE_NUMBER_PATTERN.search(str((doc.metadata or {}).get(key, "")))
    if not match:
        return None
    return cn_number_to_int(match.group(1))


def scope_key(doc: Document) -> tuple[str, str, str]:
    meta = doc.metadata or {}
    return tuple(str(meta.get(field, "")) for field in _SECTION_KEYS)  # type: ignore[return-value]


def _doc_identity(doc: Document) -> tuple:
    meta = doc.metadata or {}
    return (
        str(meta.get("source", "")),
        str(meta.get("article_no", "")),
        str(meta.get("chunk_article_end", "")),
        len(doc.page_content),
    )


def build_scope_index(corpus: Iterable[Document]) -> dict[tuple, list[Document]]:
    """按 (source, chapter, section) 分组并按首条号排序；条号不可解析的排在尾部。"""
    grouped: dict[tuple, list[Document]] = {}
    for doc in corpus:
        grouped.setdefault(scope_key(doc), []).append(doc)
    for docs in grouped.values():
        docs.sort(key=lambda d: (article_number(d, "article_no") is None,
                                 article_number(d, "article_no") or 0))
    return grouped


def expand_with_neighbors(
    hits: list[Document],
    corpus: Iterable[Document],
    articles_per_side: int = 1,
    max_total_chars: int = 4000,
) -> list[Document]:
    """在证据预算内补齐每条命中的前后相邻 chunk，输出按条文顺序排列。"""
    if not hits:
        return []

    corpus_docs = list(corpus)
    if not corpus_docs:
        return list(hits)

    grouped = build_scope_index(corpus_docs)

    selected: dict[tuple, Document] = {}
    for doc in hits:
        selected[_doc_identity(doc)] = doc

    used_chars = sum(len(doc.page_content) for doc in hits)
    per_side = max(0, int(articles_per_side))

    for doc in hits:
        scope = scope_key(doc)
        siblings = grouped.get(scope) or []
        if len(siblings) <= 1:
            continue
        try:
            pos = next(i for i, item in enumerate(siblings) if _doc_identity(item) == _doc_identity(doc))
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
            identity = _doc_identity(neighbor)
            if identity in selected:
                continue
            if used_chars + len(neighbor.page_content) > max_total_chars:
                continue
            metadata = dict(neighbor.metadata or {})
            metadata["expanded"] = True
            selected[identity] = Document(page_content=neighbor.page_content, metadata=metadata)
            used_chars += len(neighbor.page_content)

    ordered = sorted(
        selected.values(),
        key=lambda d: (
            scope_key(d),
            article_number(d, "article_no") is None,
            article_number(d, "article_no") or 0,
        ),
    )
    return ordered
