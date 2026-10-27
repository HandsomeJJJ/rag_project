"""从最终答案里抽取被真正引用的法条，生成结构化溯源数据。

只做**纯文本与元数据的对齐**，不额外调用模型，因此可以在流式结束后零成本运行。
"""

from __future__ import annotations

import re
from typing import Any

from langchain_core.documents import Document

from retrieval.neighbor_expansion import article_number

ARTICLE_MENTION_PATTERN = re.compile(r"第\s*([一二三四五六七八九十百千零〇0-9]+)\s*条")


def _normalize(answer: str) -> str:
    return re.sub(r"[*_`#|]", "", str(answer or ""))


def cited_articles(answer: str) -> list[str]:
    """按出现顺序返回答案中提到的条号（去重、保留原文写法）。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in ARTICLE_MENTION_PATTERN.finditer(_normalize(answer)):
        token = f"第{match.group(1)}条"
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def _covers(doc: Document, target: int) -> bool:
    start = article_number(doc, "article_no")
    end = article_number(doc, "chunk_article_end")
    if start is None or end is None:
        return False
    low, high = (start, end) if start <= end else (end, start)
    return low <= target <= high


def extract_citations(answer: str, docs: list[Document]) -> dict[str, Any]:
    """把答案里的条号与证据 chunk 对齐，输出前端可直接渲染的引用结构。"""
    if not docs:
        return {"cited": [], "references": []}

    citations: list[dict[str, Any]] = []
    matched_indexes: set[int] = set()

    for token in cited_articles(answer):
        match = ARTICLE_MENTION_PATTERN.fullmatch(token)
        if not match:
            continue
        number = article_number(Document(page_content="", metadata={"article_no": token}), "article_no")
        if number is None:
            continue
        for index, doc in enumerate(docs):
            if index in matched_indexes or not _covers(doc, number):
                continue
            matched_indexes.add(index)
            meta = doc.metadata or {}
            citations.append(
                {
                    "article": token,
                    "source": str(meta.get("source", "")),
                    "chapter": str(meta.get("chapter", "")),
                    "section": str(meta.get("section", "")),
                    "evidence_index": index + 1,
                    "expanded": bool(meta.get("expanded", False)),
                    "preview": doc.page_content[:80].replace("\n", " "),
                }
            )
            break

    # 没被点名但确实进了 prompt 的证据，作为参考列表一并返回。
    references = [
        {
            "article": str((doc.metadata or {}).get("article_no", "")),
            "source": str((doc.metadata or {}).get("source", "")),
            "evidence_index": index + 1,
            "cited": index in matched_indexes,
        }
        for index, doc in enumerate(docs)
    ]
    return {"cited": citations, "references": references}
