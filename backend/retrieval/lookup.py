"""在已发布的法律版本中定位条文。明确法名、条号、版本约束时不猜测其他候选。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from langchain_core.documents import Document

from core import config
from retrieval.articles import (
    NUMBER,
    ArticleKey,
    article_key,
    article_offsets,
    article_slice,
    explicit_laws,
    law_of,
    mentions,
    normalize_ranges,
)
from retrieval.neighbor_expansion import article_order

# 同一法名可来自不同上传文件，不能只以条号或法名混用这些版本。
Source = tuple[str, str, str]
_YEAR = re.compile(r"(?<!\d)(\d{4})\s*年?\s*(?:修正|修订|版|发布|颁布|通过|施行|生效)")


def source_of(doc: Document) -> Source:
    return law_of(doc), doc.metadata.get("source", ""), doc.metadata.get("version", "")


@dataclass
class Lookup:
    docs: list[Document]
    issue: str = ""
    scope: set[Source] | None = None


def _select_version(versions: dict[Source, dict], query: str) -> Source | None:
    years = set(_YEAR.findall(query))
    if years:
        # 年份仅约束用户明确指定的版本，避免把案发时间或其他数字误判为修订日期。
        field = "effective_date" if re.search(r"(施行|生效)", query) else "revision_date"
        versions = {
            key: meta for key, meta in versions.items() if str(meta.get(field, ""))[:4] in years
        }
    if len(versions) == 1:
        return next(iter(versions))
    verified = [key for key, meta in versions.items() if meta.get("status") == "已核对来源"]
    return verified[0] if len(verified) == 1 and len(years) <= 1 else None


def _range_keys(
    articles: dict[ArticleKey, list[Document]], start: ArticleKey, end: ArticleKey
) -> list[ArticleKey]:
    # 只遍历库中实际键，不能让用户给出的超大条号决定内存开销。
    keys = sorted(key for key in articles if start <= key <= end)
    if not keys or keys[0] != start or keys[-1] != end:
        return []
    for prev, cur in zip(keys, keys[1:]):
        if cur != (prev[0], prev[1] + 1) and cur != (prev[0] + 1, 0):
            return []
    return keys


def _bounded(groups: list[list[Document]]) -> Lookup:
    """尽量保留整条，首条本身超限时才允许部分展示，且始终标注截断。"""
    selected = []
    remaining = config.evidence_max_chars
    for group in groups:
        size = sum(len(d.page_content) for d in group)
        if size <= remaining:
            selected.extend(group)
            remaining -= size
            continue
        if not selected:
            for doc in group:
                if remaining <= 0:
                    break
                selected.append(
                    doc.model_copy(update={"page_content": doc.page_content[:remaining]})
                )
                remaining -= len(doc.page_content)
        if selected:
            last = selected[-1]
            selected[-1] = last.model_copy(
                update={"metadata": {**last.metadata, "evidence_truncated": True}}
            )
        return Lookup(selected, "truncated")
    return Lookup(selected)


class LegalIndex:
    def __init__(self, docs: list[Document]):
        self.versions: dict[str, dict[Source, dict]] = {}
        self.articles: dict[Source, dict[ArticleKey, list[Document]]] = {}
        for doc in docs:
            source = source_of(doc)
            self.versions.setdefault(law_of(doc), {})[source] = doc.metadata
            articles = self.articles.setdefault(source, {})
            for key in article_offsets(doc):
                articles.setdefault(key, []).append(doc)
        self.names = set(self.versions)

    def references(self, doc: Document):
        """只跟随同法同版本正文中的显式“本法第X条”引用，限一跳。"""
        articles = self.articles.get(source_of(doc), {})
        for match in NUMBER.finditer(doc.page_content):
            if not doc.page_content[: match.start()].rstrip().endswith("本法"):
                continue
            key = article_key(match[0])
            for target in articles.get(key, []):
                yield article_slice(target, key)

    def lookup(self, query: str, *, exact: bool = True) -> Lookup:
        query = normalize_ranges(query)
        targets = mentions(query, self.names)
        names = set(explicit_laws(query, self.names))
        names.update(t.law for t in targets if t.law)
        if names - self.names:
            return Lookup([], "unknown_law")
        sources = {}
        for law in names:
            source = _select_version(self.versions[law], query)
            if source is None:
                return Lookup([], "ambiguous_version")
            sources[law] = source
        if len(targets) < len(NUMBER.findall(query)):
            return Lookup([], "missing_article")
        if not targets or not exact:
            if names:
                return Lookup([], scope=set(sources.values()))
            if any(len(v) > 1 for v in self.versions.values()):
                # 未提法名的语义问题也不能把同名新旧版本混在一起。
                allowed = {_select_version(v, query) for v in self.versions.values()}
                allowed.discard(None)
                return Lookup([], scope=allowed) if allowed else Lookup([], "ambiguous_version")
            return Lookup([])

        requested = {}
        previous = None
        for target in targets:
            if not target.law and len(names) != 1:
                return Lookup([], "ambiguous_law")
            law = target.law or next(iter(names))
            source = sources[law]
            articles = self.articles[source]
            keys = [target.key]
            if previous and target.range_end:
                if previous[0] != source or previous[1] > target.key:
                    return Lookup([], "invalid_range")
                keys = _range_keys(articles, previous[1], target.key)
            if not keys or target.key not in articles:
                return Lookup([], "missing_article")
            for key in keys:
                requested[source, key] = articles[key]
            previous = source, target.key

        groups = []
        for (_, key), matched in requested.items():
            ordered = sorted(matched, key=article_order)
            if any(
                int(doc.metadata.get("article_piece_total", 1)) > len(ordered) for doc in ordered
            ):
                return Lookup([], "missing_article")
            groups.append([article_slice(doc, key) for doc in ordered])
        return _bounded(groups)
