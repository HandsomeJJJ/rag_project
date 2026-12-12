from __future__ import annotations

from pathlib import Path

from langchain_chroma import Chroma
from langchain_core.documents import Document

from core import config
from infra.catalog import Catalog
from ingestion import official
from ingestion.legal_chunker import (
    build_chunks_from_article_units,
    parse_legal_article_units,
)
from ingestion.legal_preprocess import preprocess_legal_text
from ingestion.versions import backfill
from retrieval.articles import doc_identity, law_name


def _legacy_aliases(docs: list[Document]) -> dict[str, str]:
    """仅在旧文件全部正文可由当前原文核实时，纠正曾经误写的 paper.txt。"""
    aliases = {}
    labor = [
        d.page_content
        for d in docs
        if d.metadata.get("source") == "paper.txt" and not d.metadata.get("version")
    ]
    raw = Path(config.data_directory) / "Labor_Law.txt"
    if labor and raw.is_file():
        units = parse_legal_article_units(
            preprocess_legal_text(raw.read_text(encoding="utf-8-sig"))
        )
        expected, _ = build_chunks_from_article_units(units, 600)
        if sorted(labor) == sorted(expected):
            aliases["paper.txt"] = "Labor_Law.txt"
    return aliases


class VectorStoreService:
    def __init__(self, embedding):
        self.catalog = Catalog(config.persist_directory, config.collection_name)
        self.vector_store = Chroma(
            collection_name=config.collection_name,
            embedding_function=embedding,
            persist_directory=config.persist_directory,
        )

    def snapshot_key(self):
        return self.catalog.versions(), config.retrieval_source_filter, official.stamp()

    def get_all_documents(self, key=None) -> list[Document]:
        versions, source_filter, supplement = key if key is not None else self.snapshot_key()
        active = dict(versions)
        # 仅在首次读取或清单变化时执行，包含尚未迁移到版本清单的旧数据。
        data = self.vector_store.get(include=["documents", "metadatas"])
        raw = [
            Document(id=i, page_content=text or "", metadata=m or {})
            for i, text, m in zip(data["ids"], data["documents"], data["metadatas"])
        ]
        aliases = _legacy_aliases(raw)
        visible = []
        for doc in raw:
            meta = doc.metadata
            source = meta.get("source", "")
            if not meta.get("version"):
                source = aliases.get(source, source)
            if source_filter and source != source_filter:
                continue
            if active.get(source) != meta.get("version"):
                continue
            if not meta.get("version"):
                meta.update(source=source, version="legacy", law_name=law_name(source))
                meta["chunk_id"] = doc_identity(doc)
            backfill(meta)
            visible.append(doc)
        if supplement:
            visible.extend(official.supplement(visible, source_filter))
        return visible

    def query_snapshot(self, query: str, top_k: int, by_id: dict[str, Document]) -> list[Document]:
        if not by_id:
            return []
        # Chroma 在向量排序前限制候选 ID，防止其他版本占据 TopK 名额。
        matches = self.vector_store.similarity_search(query, k=top_k, ids=list(by_id))
        return [by_id[d.id] for d in matches if d.id in by_id]

    def get_vector_docs(self, query: str, top_k: int) -> list[Document]:
        return self.query_snapshot(
            query, top_k, {d.id: d for d in self.get_all_documents() if d.id}
        )
