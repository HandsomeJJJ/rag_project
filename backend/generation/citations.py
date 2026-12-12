"""只将可在本轮证据中唯一定位的引用显示给用户。"""

from __future__ import annotations

from typing import Any

from langchain_core.documents import Document

from ingestion.versions import source_metadata
from retrieval.articles import article_offsets, doc_identity, law_of, mentions


def cited_articles(answer: str) -> list[str]:
    return list(dict.fromkeys(m.token for m in mentions(answer, set())))


def extract_citations(answer: str, docs: list[Document]) -> dict[str, Any]:
    offsets = [article_offsets(d) for d in docs]
    references = [
        {
            "article": d.metadata.get("article_no", ""),
            **source_metadata(d.metadata),
            "law_name": law_of(d),
            "chunk_id": doc_identity(d),
            "evidence_index": i + 1,
            "cited": False,
        }
        for i, d in enumerate(docs)
    ]
    citations, unresolved = [], []
    seen = set()
    for mention in mentions(answer, {r["law_name"] for r in references}):
        candidates = [
            i
            for i, ref in enumerate(references)
            if mention.key in offsets[i]
            and (not mention.law or ref["law_name"] == mention.law)
            and (mention.evidence is None or mention.evidence == i + 1)
        ]
        if len(candidates) != 1:
            unresolved.append(
                {
                    "article": mention.token,
                    "law_name": mention.law,
                    "reason": "多个候选，需核实" if candidates else "未匹配到本轮证据",
                }
            )
            continue
        i = candidates[0]
        key = (references[i]["chunk_id"], mention.key)
        if key in seen:
            continue
        seen.add(key)
        refs = references[i]
        refs["cited"] = True
        doc = docs[i]
        offset = offsets[i][mention.key]
        end = min([n for n in offsets[i].values() if n > offset] + [len(doc.page_content)])
        body = doc.page_content[offset:end].strip()
        total = doc.metadata.get("article_piece_total", 1)
        partial = bool(doc.metadata.get("evidence_truncated"))
        if total > 1:
            pieces = {
                d.metadata.get("article_piece", 1): d.page_content
                for j, d in enumerate(docs)
                if references[j]["source"] == refs["source"]
                and references[j]["version"] == refs["version"]
                and mention.key in offsets[j]
            }
            body = "\n".join(pieces[j] for j in sorted(pieces))
            if len(pieces) != total:
                partial = True
                unresolved.append(
                    {
                        "law_name": refs["law_name"],
                        "article": mention.token,
                        "reason": "仅检索到部分分片，请查看完整条文",
                    }
                )
        citations.append(
            {
                **refs,
                "article": mention.token,
                "chapter": doc.metadata.get("chapter", ""),
                "section": doc.metadata.get("section", ""),
                "expanded": bool(doc.metadata.get("expanded", False)),
                "text": "" if partial else body,
                "partial": partial,
                "preview": body[:120].replace("\n", " "),
            }
        )
    payload = {"cited": citations, "references": references}
    if unresolved:
        payload["unresolved"] = unresolved
    return payload
