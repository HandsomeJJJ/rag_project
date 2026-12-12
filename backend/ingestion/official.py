"""显式同步官方公开法规。正文哈希和条号均须匹配，整批校验成功才原子发布。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests
from langchain_core.documents import Document

from core import config
from ingestion.legal_chunker import build_chunks_from_article_units, parse_legal_article_units
from retrieval.articles import article_key

SOURCES = json.loads(Path(__file__).with_name("sources.json").read_text(encoding="utf-8"))
_TITLE = re.compile(r"^第[一二三四五六七八九十百千零〇0-9]+条(?:之[一二三四五六七八九十]+)?")


def extract(page, name):
    """保留条、款、项和层级，去掉网页目录、导航、附件及同页新闻。"""
    raw = re.sub(r"(?si)<(script|style)\b.*?</\1>", "", page)
    raw = re.sub(r"(?i)<(?:/p|br|/div)\b[^>]*>", "\n", raw)
    lines = [
        " ".join(x.split()) for x in unescape(re.sub(r"<[^>]+>", "", raw)).splitlines() if x.strip()
    ]
    start = next(i for i, x in enumerate(lines) if x.startswith("第一条"))
    end = max(i for i, x in enumerate(lines) if _TITLE.match(x)) + 1
    if name == "刑法":
        end = lines.index("附件一", end)
    body = []
    # 只回溯首条所属的层级，不读目录。
    for header in ("第一节", "第一章", "第一分编", "第一编"):
        if start and lines[start - 1].startswith(header):
            start -= 1
    for line in lines[start:end]:
        if line in {"附则", "附 则", "附  则"}:
            line = "附则"
        if name == "劳动法":
            line = _TITLE.sub(lambda m: m[0] + " ", line, 1)
            line = " ".join(line.split())
        body.append(line)
    return "\n".join(body)


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


def validate(spec, body):
    if digest(body) != spec["digest"]:
        raise ValueError(f"{spec['name']} 官方正文与已核对版本不同，请先复核来源和修订日期")
    units = parse_legal_article_units(body)
    keys = [article_key(u["article_no"]) for u in units]
    if (
        len(keys) != spec["count"]
        or None in keys
        or keys != sorted(set(keys))
        or [i for i, n in keys if n == 0] != list(range(1, spec["last"] + 1))
    ):
        raise ValueError(f"{spec['name']} 条号校验失败")
    return units


def download(spec):
    response = requests.get(
        spec["url"],
        timeout=(8, 25),
        headers={
            "User-Agent": "LegalLibrarySync/1.0 (+https://github.com/HandsomeJJJ/rag_project)"
        },
    )
    response.raise_for_status()
    body = extract(response.content.decode("utf-8-sig"), spec["name"])
    validate(spec, body)
    return body


def path():
    return Path(config.persist_directory) / "official.json"


def stamp():
    if os.getenv("USE_OFFICIAL_LIBRARY", "1") == "0":
        return None
    try:
        stat = path().stat()
        return stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def sync(apply=False):
    with ThreadPoolExecutor(max_workers=4) as workers:
        texts = list(workers.map(download, SOURCES))
    for spec, body in zip(SOURCES, texts, strict=True):
        validate(spec, body)
        print(spec["name"], spec["revision_date"], spec["count"], "条")
    if not apply:
        return
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as temp:
        json.dump(
            {s["name"]: t for s, t in zip(SOURCES, texts, strict=True)}, temp, ensure_ascii=False
        )
    os.replace(temp.name, target)
    print("已发布至", target)


def load_documents():
    contents = json.loads(path().read_text(encoding="utf-8"))
    docs = []
    for spec in SOURCES:
        name = spec["name"]
        units = validate(spec, contents[name])
        texts, metas = build_chunks_from_article_units(units, config.chunk_size)
        for i, (text, meta) in enumerate(zip(texts, metas, strict=True)):
            meta.update(
                law_name=name,
                source=name + "（官方）.txt",
                version=spec["digest"],
                revision_date=spec["revision_date"],
                effective_date=spec["effective_date"],
                status="已核对来源",
                source_url=spec["url"],
                chunk_id=f"official:{spec['digest']}:{i}",
            )
            docs.append(Document(page_content=text, metadata=meta))
    return docs


def supplement(visible, source_filter):
    """仅在文件、法名、条号、正文均相符时沿用原来源。部分重合只复用相同块的向量。"""

    def key(doc):
        # 空白、全角和半角标点不影响对照，不能仅按文件名认定上传版本。
        body = "".join(unicodedata.normalize("NFKC", doc.page_content).split())
        return doc.metadata.get("article_no"), body

    grouped = defaultdict(list)
    for doc in load_documents():
        grouped[doc.metadata["law_name"]].append(doc)
    for law, official in grouped.items():
        local = [d for d in visible if d.metadata.get("law_name") == law]
        by_text = {key(d): d for d in local}
        spec = official[0].metadata
        if (
            len({d.metadata.get("source") for d in local}) == 1
            and len(local) == len(official)
            and all(d.metadata.get("revision_date") == spec["revision_date"] for d in local)
            and all(key(d) in by_text for d in official)
        ):
            for doc in local:
                doc.metadata.update(
                    {
                        k: spec[k]
                        for k in ("revision_date", "effective_date", "source_url", "status")
                    }
                )
            continue
        for doc in official:
            if source_filter and source_filter != doc.metadata["source"]:
                continue
            other = by_text.get(key(doc))
            if other and other.id:
                doc.metadata["vector_id"] = other.id
            yield doc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="发布到本地关键词索引，不调用向量服务")
    sync(parser.parse_args().apply)
