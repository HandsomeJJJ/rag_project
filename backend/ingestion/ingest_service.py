"""按版本增量写入，已完成的批次可复用，提交前的分块不会参与检索。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from langchain_chroma import Chroma
from langchain_community.embeddings import DashScopeEmbeddings

from core import config
from infra.catalog import Catalog
from ingestion.legal_chunker import (
    build_chunks_from_article_units,
    parse_legal_article_units,
)
from ingestion.legal_preprocess import preprocess_legal_text
from ingestion.versions import declared_dates
from retrieval.articles import law_name

CHUNKER_VERSION = "legal-v2"


def add_texts_in_batches(chroma, texts, metadatas, batch_size: int = 10, *, ids=None):
    if len(texts) != len(metadatas) or (ids is not None and len(ids) != len(texts)):
        raise ValueError("texts、metadatas 和 ids 数量必须一致")
    if not 1 <= batch_size <= 10:
        raise ValueError("批量大小应为 1 至 10")
    for start in range(0, len(texts), batch_size):
        end = start + batch_size
        kwargs = {} if ids is None else {"ids": ids[start:end]}
        chroma.add_texts(texts[start:end], metadatas=metadatas[start:end], **kwargs)


def prepare_document(data: str, filename: str):
    filename = Path(filename).name
    if not filename or "\n" in filename or "\r" in filename:
        raise ValueError("文件名无效")
    name = law_name(filename, data)
    text = preprocess_legal_text(data)
    units = parse_legal_article_units(text)
    chunks, metas = build_chunks_from_article_units(
        units, max_chars=config.chunk_size, overlap_articles=config.chunk_overlap_articles
    )
    # 文本、法名、来源、切分与嵌入模型都参与版本号，避免不同版本相互覆盖。
    identity = [
        name,
        filename,
        CHUNKER_VERSION,
        str(config.chunk_size),
        str(config.chunk_overlap_articles),
        config.embedding_model_name,
        text,
    ]
    dates = declared_dates(data)
    if dates:
        identity.extend(f"{key}={value}" for key, value in sorted(dates.items()))
    version = hashlib.sha256("\0".join(identity).encode()).hexdigest()
    for i, meta in enumerate(metas):
        meta.update(
            source=filename,
            law_name=name,
            version=version,
            chunk_id=f"{version}:{i}",
            embedding_model=config.embedding_model_name,
            chunker=CHUNKER_VERSION,
            **dates,
        )
    return chunks, metas


class KnowledgeBaseService:
    def __init__(self, *, collection_name: str | None = None, embedding=None):
        self.collection = collection_name or config.collection_name
        self.catalog = Catalog(config.persist_directory, self.collection)
        self.chroma = Chroma(
            collection_name=self.collection,
            embedding_function=embedding or DashScopeEmbeddings(model=config.embedding_model_name),
            persist_directory=config.persist_directory,
        )

    def upload_by_str(self, data: str, filename: str):
        chunks, metas = prepare_document(data, filename)
        if not chunks:
            return "[Warn] 未解析到可入库的内容"
        source, version = metas[0]["source"], metas[0]["version"]
        ids = [m["chunk_id"] for m in metas]
        with self.catalog.writer() as conn:
            existing = set(self.chroma.get(where={"version": version}, include=[])["ids"])
            expected = set(ids)
            if existing == expected and dict(self.catalog.versions()).get(source) == version:
                return "[Repeat] 内容已存在知识库"
            missing = [i for i, cid in enumerate(ids) if cid not in existing]
            add_texts_in_batches(
                self.chroma,
                [chunks[i] for i in missing],
                [metas[i] for i in missing],
                ids=[ids[i] for i in missing],
            )
            actual = set(self.chroma.get(where={"version": version}, include=[])["ids"])
            if actual != expected:
                raise RuntimeError("分块校验未通过，未切换版本")
            self.catalog.publish(conn, source, version, config.embedding_model_name, len(ids))
        return f"[Success] 已入库 {len(chunks)} 个分块，版本 {version[:12]}"
