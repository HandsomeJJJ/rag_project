"""对固定 TXT 做离线检索评测，或汇总独立答卷。默认不读取保留题。详见 quality.md。"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evaluate_retrieval import complete_articles, load_corpus
from langchain_core.messages import AIMessage, HumanMessage

from core import config
from generation.planning import merge_evidence, plan_questions
from ingestion import official
from retrieval.articles import mentions
from retrieval.hybrid_retriever import HybridRetrieverService

GROUPS = dict(
    zip("ABCDEFG", ["精确", "自然语言", "口语", "复杂", "追问", "关联", "缺库或错误前提"])
)
RATINGS = ("factually_correct", "evidence_supported", "citation_correct", "appropriate_abstention")
CORPUS = {
    "Edu_Law.txt": "49b272e527a31c038496d79a109888802da13f79acb919a85822224225b0268b",
    "Labor_Law.txt": "66e3d02e196881f4a5a1cb12f4eb46361bdfdbedac9707ba019a5ff435cca28a",
    "中华人民共和国刑法.txt": "65aed00fe3628915ee0aadb955c842910d86179ed066e6a883ea1ce9c99b0314",
}
NAMES = {"教育法", "劳动法", "刑法"}
Article = tuple[str, int]


@dataclass(frozen=True)
class Case:
    id: str
    question: str
    targets: frozenset[Article]
    history: tuple[str, ...] = ()

    @property
    def group(self):
        return GROUPS[self.id[0]]

    def task(self):
        return {
            "id": self.id,
            "history": list(self.history),
            "question": self.question,
            "answer": "",
            "review": dict.fromkeys(RATINGS),
        }


def load_cases(split: str) -> list[Case]:
    path = Path(__file__).with_name(f"quality_{split}.tsv")
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        case_id, labels, question, *history = line.split("\t")
        targets = set()
        if labels != "-":
            for pair in labels.split():
                law, numbers = pair.split(":")
                targets.update((law, int(n)) for n in numbers.split(","))
        cases.append(
            Case(case_id, question, frozenset(targets), () if history == ["-"] else tuple(history))
        )
    return cases


def evaluate(cases: list[Case], *, expanded=False) -> dict:
    docs, _, hashes = load_corpus()
    if hashes != CORPUS:
        raise ValueError("三份原文与题库所用快照不一致，请先复核目标条号和版本")
    if expanded:
        if not official.stamp():
            raise ValueError("请先运行 python -m ingestion.official --apply")
        docs.extend(official.supplement(docs, ""))
        # 保留历史记录对词频的影响，由检索器按版本选择可用证据。
    available = complete_articles(
        d for d in docs if not expanded or d.metadata.get("status") != "历史版本"
    )
    service = HybridRetrieverService(lambda *_: [], lambda: docs, vector_k=0, expand_neighbors=True)
    snapshot = service.snapshot()
    rows = defaultdict(Counter)
    misses = []
    for case in cases:
        if not case.targets <= available:
            raise ValueError(f"{case.id} 目标条文在语料中缺失")
        history = []
        if case.history:
            user, assistant = case.history
            history = [HumanMessage(content=user), AIMessage(content=assistant)]
        plans = plan_questions(case.question, history, snapshot.names)
        groups = []
        for query in plans:
            result, metrics = service.retrieve_with_metrics(query)
            if metrics["bm25_status"] in ("failed", "timeout"):
                raise RuntimeError(f"{case.id} 关键词检索失败，请重试")
            groups.append(result)
        evidence = merge_evidence(groups, config.evidence_max_chars)
        row = rows[case.group]
        row["questions"] += 1
        if not case.targets:
            row["no_evidence_returned"] += int(not evidence)
            if evidence:
                misses.append(case.id)
            continue
        # 前六命中基于原始问题，不含改写、直查、拆分和邻条。
        baseline = snapshot.bm25.invoke(case.question)[:6]
        keyword = snapshot.keyword(case.question, None)[:6]
        row["target_articles"] += len(case.targets)
        row["bm25_hits@6"] += len(case.targets & complete_articles(baseline))
        row["keyword_hits@6"] += len(case.targets & complete_articles(keyword))
        covered = case.targets & complete_articles(evidence)
        row["evidence_hits"] += len(covered)
        row["fully_covered"] += int(covered == case.targets)
        if covered != case.targets:
            misses.append(case.id)
    totals = Counter()
    for group, counts in rows.items():
        if group != GROUPS["G"]:
            totals.update(counts)
    return {"in_scope": dict(totals), "groups": dict(rows), "incomplete_or_unexpected": misses}


def review(cases: list[Case], path: Path) -> dict:
    """人工评分分母只取该项有效布尔值，空项和缺答单列，避免把未评当作通过。"""
    index = {c.id: c for c in cases}
    seen = set()
    counts = Counter()
    grades = defaultdict(Counter)
    group_grades = defaultdict(lambda: defaultdict(Counter))
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        entry = json.loads(line)
        key = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(key, str) or key not in index or key in seen:
            raise ValueError(f"答卷第 {i} 行题号未知或重复")
        seen.add(key)
        case = index[key]
        if entry.get("question") != case.question or entry.get("history") != list(case.history):
            raise ValueError(f"{key} 题目或上下文不匹配")
        answer, ratings = entry.get("answer"), entry.get("review", {})
        if (
            not isinstance(answer, str)
            or not isinstance(ratings, dict)
            or ratings.keys() - set(RATINGS)
        ):
            raise ValueError(f"{key} 回答或评分字段有误")
        for name, value in ratings.items():
            if value is None:
                continue
            if (name == "appropriate_abstention") == bool(case.targets):
                raise ValueError(f"{key} 该题不适用评分项 {name}")
            if not isinstance(value, bool) or not answer.strip():
                raise ValueError(f"{key} 仅可给非空回答填写布尔评分")
            for bucket in (grades[name], group_grades[case.group][name]):
                bucket["reviewed"] += 1
                bucket["passed"] += int(value)
        if not answer.strip():
            continue
        counts["answered"] += 1
        if case.targets:
            # 文本命中不判断引文归属、法规有效性或结论对错。
            cited = {(m.law, m.key[0]) for m in mentions(answer, NAMES) if not m.key[1]}
            counts["positive_answers"] += 1
            counts["explicit_targets_complete"] += int(case.targets <= cited)
    return {
        "answered": counts["answered"],
        "unanswered": len(cases) - counts["answered"],
        "positive_answers": counts["positive_answers"],
        "explicit_targets_complete": counts["explicit_targets_complete"],
        "human_review": dict(grades),
        "human_review_by_group": dict(group_grades),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--split", choices=["dev", "holdout"], default="dev", help="仅在冻结后选择 holdout"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--expanded",
        action="store_true",
        help="只用官方补充库与三份原文对照原开发正例，排除已失效的缺库标签",
    )
    mode.add_argument("--export", type=Path, help="导出待填答卷 JSONL，不覆盖已有文件")
    mode.add_argument("--review", type=Path, help="汇总已填答卷 JSONL，不会调用模型")
    args = parser.parse_args()
    if args.expanded and args.split != "dev":
        parser.error("扩库诊断仅支持开发正例，保留题沿用固定语料")
    cases = load_cases(args.split)
    if args.expanded:
        cases = [c for c in cases if c.targets]
    try:
        if args.export:
            with args.export.open("x", encoding="utf-8") as output:
                for case in cases:
                    print(json.dumps(case.task(), ensure_ascii=False), file=output)
            result = {"exported": len(cases)}
        elif args.review:
            result = review(cases, args.review)
        else:
            result = evaluate(cases, expanded=args.expanded)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            {
                "split": "expanded-dev" if args.expanded else args.split,
                "questions": len(cases),
                "note": "合成题，标注未经独立人工核验。检索覆盖和显式条号均不能代表回答准确率。",
                **result,
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
