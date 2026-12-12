"""检索开发集。默认离线；--online 会调用向量与精排服务，向外部服务发送下列合成问题及对应候选原文。

在 backend 运行 python test/evaluate_retrieval.py，加 --stress 复测追问与连续条文。
精确定位检查从仓库 TXT 构造，
小型语义集只作开发诊断。在线消融使用当前已发布集合，复用同一批候选。
七类离线问题和人工评分见同目录 quality_eval.py 和 quality.md。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage

from core import config
from generation.citations import extract_citations
from generation.planning import plan_questions
from infra.vector_store import VectorStoreService
from ingestion import official
from ingestion.ingest_service import prepare_document
from ingestion.legal_chunker import parse_legal_article_units
from ingestion.legal_preprocess import preprocess_legal_text
from retrieval.articles import article_key, article_offsets, law_of
from retrieval.hybrid_retriever import HybridRetrieverService, rrf_fuse
from retrieval.neighbor_expansion import expand_with_neighbors
from retrieval.reranker import rerank_documents

# 手工指定单个核心条文，非独立测试集；不对法律有效性作判断。
DEVELOPMENT = [
    ("招人时可以因为我是女生就拒绝录用吗", "劳动法", 13),
    ("劳动合同一定要签书面的吗", "劳动法", 19),
    ("入职试用期最长能有多久", "劳动法", 21),
    ("员工每周至少能休息几天", "劳动法", 38),
    ("老板能不能用实物代替每月工资", "劳动法", 50),
    ("劳动争议能直接申请仲裁吗", "劳动法", 79),
    ("义务教育要读几年", "教育法", 19),
    ("学校有哪些办学权利", "教育法", 29),
    ("男女升学就业的权利是否相同", "教育法", 37),
    ("家境困难但符合入学条件的学生能获得资助吗", "教育法", 38),
    ("学生作为受教育者有哪些权利", "教育法", 43),
    ("冒名顶替别人入学如何处理", "教育法", 77),
    ("什么情况下属于过失犯罪", "刑法", 15),
    ("已经着手实行却因外部原因没得逞属于什么情形", "刑法", 23),
    ("行为人主动放弃犯罪算中止吗", "刑法", 24),
    ("共同犯罪中只起辅助作用的人叫什么", "刑法", 27),
    ("主动投案并如实说明罪行叫什么", "刑法", 67),
    ("累犯能适用缓刑吗", "刑法", 74),
]


def hit(docs, law, key):
    return any(law_of(d) == law and key in article_offsets(d) for d in docs)


def complete_articles(docs) -> set[tuple[str, int]]:
    """评测快照只有主条号。长条必须覆盖全部分片，重复命中同一片只计一次。"""
    pieces = defaultdict(set)
    required = {}
    for doc in docs:
        for n, sub in article_offsets(doc):
            if not sub:
                key = law_of(doc), n
                pieces[key].add(int(doc.metadata.get("article_piece", 1)))
                required[key] = int(doc.metadata.get("article_piece_total", 1))
    return {key for key, found in pieces.items() if found == set(range(1, required[key] + 1))}


def load_corpus():
    docs, targets = [], []
    hashes = {}
    # 快照中三个文件都是从第一条开始的连续主条号，更新语料时一并核对该基准。
    for name, law, count in (
        ("Edu_Law.txt", "教育法", 86),
        ("Labor_Law.txt", "劳动法", 107),
        ("中华人民共和国刑法.txt", "刑法", 452),
    ):
        raw = (Path(config.data_directory) / name).read_text(encoding="utf-8-sig")
        hashes[name] = hashlib.sha256(raw.encode()).hexdigest()
        texts, metas = prepare_document(raw, name)
        docs.extend(Document(page_content=t, metadata=m) for t, m in zip(texts, metas))
        units = parse_legal_article_units(preprocess_legal_text(raw))
        if [article_key(u["article_no"]) for u in units] != [(n, 0) for n in range(1, count + 1)]:
            raise ValueError(f"{name} 的条号与仓库基准不一致，请检查切分或语料变更")
        targets.extend((law, u["article_no"]) for u in units)
    return docs, targets, hashes


def offline():
    docs, targets, _ = load_corpus()
    service = HybridRetrieverService(lambda *_: [], lambda: docs, vector_k=0)
    snapshot = service._load_snapshot()
    scores = {"chunks": len(docs), "titles_per_style": len(targets)}
    for style in ["中文", "阿拉伯"]:
        direct = keyword = verified = 0
        for law, title in targets:
            key = article_key(title)
            if style == "阿拉伯":
                title = f"第{key[0]}条" + (f"之{key[1]}" if key[1] else "")
            query = f"《{law}》{title}"
            result = snapshot.exact(query)
            direct += hit(result, law, key)
            cited = extract_citations("[1]" + query, result)["cited"]
            verified += bool(
                cited
                and cited[0]["law_name"] == law
                and cited[0]["chunk_id"] == result[0].metadata["chunk_id"]
                and article_key(cited[0]["article"]) == key
            )
            keyword += hit(snapshot.bm25.invoke(query), law, key)
        scores[style] = {
            "exact_hits": direct,
            "verified_citations": verified,
            "bm25_hits@20": keyword,
        }
        if direct != len(targets) or verified != len(targets):
            raise AssertionError(
                f"{style}条号共 {len(targets)} 条，直查命中 {direct}，引用通过 {verified}"
            )
    scores["development_size"] = len(DEVELOPMENT)
    scores["development_bm25_hits@6"] = sum(
        hit(snapshot.bm25.invoke(q)[:6], law, (n, 0)) for q, law, n in DEVELOPMENT
    )
    return scores


def stress():
    """用同一组确定模板扫描三份 TXT，不依赖问答题库，也不做语义评分。"""
    docs, targets, _ = load_corpus()
    snapshot = HybridRetrieverService(lambda *_: [], lambda: docs, vector_k=0).snapshot()
    counts = Counter(law for law, _ in targets)
    result = {}
    for width, name in ((1, "followup"), (5, "range_5"), (10, "range_10")):
        tested = full = truncated = extra = 0
        for law, total in counts.items():
            history = [HumanMessage(content=f"我想了解《{law}》"), AIMessage(content="想看哪条？")]
            for start in range(1, total + 2 - width):
                tested += 1
                end = start + width - 1
                if width == 1:
                    planned = plan_questions(f"那第{start}条呢？", history, snapshot.names)
                    found = snapshot.exact(planned[0]) if len(planned) == 1 else []
                else:
                    found = snapshot.exact(f"《{law}》第{start}条至第{end}条")
                expected = {(law, n) for n in range(start, end + 1)}
                actual = complete_articles(found)
                cut = any(d.metadata.get("evidence_truncated") for d in found)
                truncated += int(cut)
                full += int(not cut and expected <= actual)
                extra += int(bool(actual - expected))
        result[name] = {
            "queries": tested,
            "fully_covered": full,
            "truncated": truncated,
            "unexpected_articles": extra,
        }
    return result


def installed():
    """在独立的当前库副本上检查官方文档的逐条路由与引用全文，不请求向量或生成。"""
    if not official.stamp():
        raise ValueError("请先在 backend 运行 python -m ingestion.official --apply 并启用同步源")
    with TemporaryDirectory() as directory:
        copytree(config.persist_directory, directory, dirs_exist_ok=True)
        with patch.object(config, "persist_directory", directory):
            store = VectorStoreService(None)
            service = HybridRetrieverService(
                store.get_vector_docs, store.get_all_documents, vector_k=0, vector_store=store
            )
            snap = service.snapshot()
            contents = json.loads(official.path().read_text(encoding="utf-8"))
    counts = {}

    def normalized(text):
        return "".join(unicodedata.normalize("NFKC", text).split())

    for spec in official.SOURCES:
        name = spec["name"]
        counts[name] = 0
        for unit in official.validate(spec, contents[name]):
            q = f"《{name}》{unit['article_no']}"
            refs = extract_citations("[1]" + q, snap.exact(q))["cited"]
            if (
                len(refs) != 1
                or refs[0]["status"] != "已核对来源"
                or refs[0]["source_url"] != spec["url"]
                or normalized(refs[0]["text"]) != normalized(unit["text"])
            ):
                raise ValueError(f"{q} 的版本、引用或正文不完整，请检查来源和过滤条件")
            counts[name] += 1
    return {"verified": counts, "total": sum(counts.values()), "snapshot_chunks": len(snap.docs)}


def online():
    from langchain_community.embeddings import DashScopeEmbeddings

    store = VectorStoreService(DashScopeEmbeddings(model=config.embedding_model_name))
    service = HybridRetrieverService(
        store.get_vector_docs, store.get_all_documents, vector_store=store
    )
    snap = service._load_snapshot()
    if any(not hit(snap.docs, law, (n, 0)) for _, law, n in DEVELOPMENT):
        raise RuntimeError("当前集合未覆盖全部开发集目标，请核对集合及来源过滤")
    counts = {}
    for q, law, n in DEVELOPMENT:
        scope = snap.legal.lookup(q).scope
        vector = store.query_snapshot(q, 20, snap.vector_documents(scope))
        bm25 = snap.keyword(q, scope)
        rrf = rrf_fuse([vector, bm25], 20)
        reranked = rerank_documents(q, rrf, 6)
        if not any("rerank_score" in d.metadata for d in reranked):
            raise RuntimeError("精排未成功，不能把降级结果纳入消融")
        neighbors = expand_with_neighbors(reranked, snap.docs, index=snap.scope_index)
        # 邻条按正文重排，单列 4000 字条件下的证据覆盖，不混作相同 K 对照。
        for method, result in {
            "vector@6": vector[:6],
            "bm25@6": bm25[:6],
            "rrf@6": rrf[:6],
            "rerank@6": reranked,
            "rerank_neighbors_4000chars": neighbors,
        }.items():
            counts[method] = counts.get(method, 0) + int(hit(result, law, (n, 0)))
    return {"collection": config.collection_name, "questions": len(DEVELOPMENT), "hits": counts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--online", action="store_true", help="在已发布库上运行付费消融")
    mode.add_argument("--installed", action="store_true", help="核对本机已安装的官方法条与版本")
    mode.add_argument("--stress", action="store_true", help="离线压力检查，测试省略法名和区间查询")
    args = parser.parse_args()
    run = (
        online
        if args.online
        else stress
        if args.stress
        else installed
        if args.installed
        else offline
    )
    print(json.dumps(run(), indent=2, ensure_ascii=False))
