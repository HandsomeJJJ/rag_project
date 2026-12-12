"""从 data/*.txt 重建独立集合，默认仅预览。复用旧向量时请先停写。"""

from __future__ import annotations

import argparse
import shutil
import tempfile
from pathlib import Path

import numpy as np
from langchain_chroma import Chroma
from langchain_community.embeddings import DashScopeEmbeddings

from core import config
from ingestion.ingest_service import KnowledgeBaseService, prepare_document
from ingestion.legal_chunker import parse_legal_article_units
from ingestion.legal_preprocess import preprocess_legal_text
from retrieval.articles import article_key


def reusable_embeddings(directory, collection, legacy_model):
    # 仅在临时副本打开源 Chroma，防止预览时改写旧库。
    if not (Path(directory) / "chroma.sqlite3").is_file():
        raise ValueError("待复用的向量库不存在")
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(directory, tmp, dirs_exist_ok=True)
        source = Chroma(
            collection_name=collection, persist_directory=tmp, create_collection_if_not_exists=False
        )
        records = source.get(include=["documents", "embeddings", "metadatas"])
        return {
            text: embedding.tolist()
            for text, embedding, meta in zip(
                records["documents"], records["embeddings"], records["metadatas"]
            )
            if (meta or {}).get("embedding_model", legacy_model) == config.embedding_model_name
        }


class CachedEmbeddings:
    def __init__(self, cache, reuse_only):
        self.cache = cache
        self.reuse_only = reuse_only
        self.model = None
        self.generated = 0

    def embed_documents(self, texts):
        missing = list(dict.fromkeys(t for t in texts if t not in self.cache))
        if missing:
            if self.reuse_only:
                raise ValueError("缺少向量，已禁止访问模型")
            if self.model is None:
                self.model = DashScopeEmbeddings(model=config.embedding_model_name)
            values = self.model.embed_documents(missing)
            self.cache.update(zip(missing, values, strict=True))
            self.generated += len(missing)
        return [self.cache[t] for t in texts]


def rebuild(collection, *, apply=False, reuse_from=None, legacy_model=None, reuse_only=False):
    if collection in (config.collection_name, reuse_from):
        raise ValueError("请使用独立集合名，不允许覆盖当前集合或复用来源")
    prepared = {}
    expected = {}
    for path in sorted(Path(config.data_directory).glob("*.txt")):
        raw = path.read_text(encoding="utf-8-sig")
        chunks, metas = prepare_document(raw, path.name)
        units = parse_legal_article_units(preprocess_legal_text(raw))
        if not chunks or any(not article_key(u["article_no"]) for u in units):
            raise ValueError(f"{path.name} 存在未识别条号或无有效正文")
        print(f"{path.name}  条文={len(units)}  分块={len(chunks)}  最长={max(map(len, chunks))}")
        prepared[path.name] = raw
        for text, meta in zip(chunks, metas, strict=True):
            expected[meta["chunk_id"]] = (text, meta)
    if not expected:
        raise ValueError("未找到可重建的 TXT")
    cache = (
        reusable_embeddings(config.persist_directory, reuse_from, legacy_model)
        if reuse_from
        else {}
    )
    missing = {text for text, _ in expected.values() if text not in cache}
    print(f"目标={collection}  合计={len(expected)}  未命中来源缓存的唯一文本={len(missing)}")
    if not apply:
        return
    if missing and reuse_only:
        raise ValueError("缺少向量，未创建新集合")
    embedding = CachedEmbeddings(cache, reuse_only)
    target = KnowledgeBaseService(collection_name=collection, embedding=embedding)
    existing = set(target.chroma.get(include=[])["ids"])
    if not existing.issubset(expected):
        raise ValueError("目标包含其他版本，请换用新集合名")
    for name, raw in prepared.items():
        target.upload_by_str(raw, name)
    rows = target.chroma.get(include=["documents", "metadatas", "embeddings"])
    if set(rows["ids"]) != set(expected):
        raise ValueError("目标集合块 ID 不一致")
    for cid, text, meta in zip(rows["ids"], rows["documents"], rows["metadatas"], strict=True):
        gold, fields = expected[cid]
        if text != gold or any(meta.get(k) != v for k, v in fields.items() if k != "create_time"):
            raise ValueError(f"分块正文或元数据不一致 {cid}")
    vectors = np.asarray(rows["embeddings"])
    if (
        vectors.ndim != 2
        or vectors.shape[0] != len(expected)
        or not np.isfinite(vectors).all()
        or np.any(np.linalg.norm(vectors, axis=1) == 0)
    ):
        raise ValueError("目标向量无效")
    print(f"校验通过  新生成={embedding.generated}  维度={vectors.shape[1]}  未自动切换集合")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="新的集合名，允许同版本续传")
    parser.add_argument("--apply", action="store_true", help="写入新集合，缺少向量时会调用付费模型")
    parser.add_argument("--reuse-from", help="仅复用此集合中模型和正文完全相同的向量")
    parser.add_argument("--legacy-model", help="手动确认未标记模型的旧向量所用模型名")
    parser.add_argument("--reuse-only", action="store_true", help="禁止调用模型，缺少向量时停止")
    rebuild(**vars(parser.parse_args()))


if __name__ == "__main__":
    main()
