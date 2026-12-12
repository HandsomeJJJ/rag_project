"""索引与溯源共用法名和条号解析，条与条之一是不同的键。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from langchain_core.documents import Document

from ingestion.legal_preprocess import ARTICLE, DIGITS

CN_DIGITS = dict(zip("零一二三四五六七八九〇", [*range(10), 0]))
CN_MULTIPLIERS = {"十": 10, "百": 100, "千": 1000}
TITLE = re.compile(rf"(?m)^({ARTICLE})(?=\s|$)")
NUMBER = re.compile(rf"第\s*({DIGITS})\s*条(?:之({DIGITS}))?")
SOURCE_ALIASES = {"Edu_Law.txt": "教育法", "Labor_Law.txt": "劳动法"}
ArticleKey = tuple[int, int]


def cn_number_to_int(text: str) -> int | None:
    raw = str(text or "").strip()
    if not raw or len(raw) > 12:
        return None
    if raw.isdigit():
        return int(raw)
    total = current = 0
    for ch in raw:
        if ch in CN_DIGITS:
            current = CN_DIGITS[ch]
        elif ch in CN_MULTIPLIERS:
            total += (current or 1) * CN_MULTIPLIERS[ch]
            current = 0
        else:
            return None
    return total + current


def article_key(text: str) -> ArticleKey | None:
    match = NUMBER.fullmatch(str(text).strip())
    if not match:
        return None
    main = cn_number_to_int(match[1])
    sub = cn_number_to_int(match[2]) if match[2] else 0
    return (main, sub) if main and sub is not None else None


def article_offsets(doc: Document) -> dict[ArticleKey, int]:
    """按正文行首定位，避免起止区间把缺失的法条当作已召回。"""
    offsets = {}
    for match in TITLE.finditer(doc.page_content):
        key = article_key(match[1])
        if key:
            offsets[key] = match.start()
    # 长条后续片没有标题，保留分片继承的首条号。
    if not offsets:
        key = article_key(doc.metadata.get("article_no", ""))
        if key:
            offsets[key] = 0
    return offsets


def short_name(name: str) -> str:
    return name.strip("《》 \t\n").removeprefix("中华人民共和国")


def law_name(source: str, raw: str = "") -> str:
    heading = raw.lstrip("\ufeff \r\n\t　").partition("\n")[0].strip()
    if re.fullmatch(r"《?[\u4e00-\u9fff]{1,64}(?:法|条例|办法|规定|法典)》?", heading):
        return short_name(heading)
    return short_name(SOURCE_ALIASES.get(source, Path(source).stem))


def law_of(doc: Document) -> str:
    return short_name(str(doc.metadata.get("law_name") or law_name(doc.metadata.get("source", ""))))


def doc_identity(doc: Document) -> str:
    meta = doc.metadata
    if meta.get("chunk_id"):
        return str(meta["chunk_id"])
    # 兼容老库，以及 BM25 复制时不保留 Document.id 的旧版本。
    fields = (
        "source",
        "version",
        "part",
        "chapter",
        "section",
        "article_no",
        "chunk_article_end",
        "article_piece",
    )
    key = "\0".join(str(meta.get(name, "")) for name in fields)
    return hashlib.sha256((key + "\0" + doc.page_content).encode()).hexdigest()


@dataclass(frozen=True)
class Mention:
    token: str
    key: ArticleKey
    law: str
    evidence: int | None


def mentions(text: str, known_names: set[str]) -> list[Mention]:
    """支持 [1]《劳动法》第1条、第二条，以及无书名号的已知法名。"""
    names = sorted((name for name in known_names if name), key=len, reverse=True)
    bare = "|".join(map(re.escape, names)) or r"(?!)"
    prefix = re.compile(
        rf"(?:\[(\d{{1,6}})\]\s*)?(?:《([^《》\n]+)》|((?:中华人民共和国)?(?:{bare})))"
        r"\s*(?:\[(\d{1,6})\]\s*)?(?:的)?\s*$"
    )
    text = re.sub(r"[*_`#|]", "", text)
    result = []
    end = 0
    for match in NUMBER.finditer(text):
        key = article_key(match[0])
        gap, end = text[end : match.start()], match.end()
        if not key:
            continue
        context = prefix.search(gap)
        if context:
            law = short_name(context[2] or context[3])
            ids = {int(n) for n in (context[1], context[4]) if n}
            # 两个矛盾的编号均不能作为唯一依据。
            evidence = 0 if len(ids) > 1 else next(iter(ids), None)
        else:
            # 未入库的裸法名也要保留，不能把另一部法的同号条文当成唯一候选。
            unknown = re.search(r"([\u4e00-\u9fff]{1,64}(?:法|条例|办法|法典))\s*的?\s*$", gap)
            law = short_name(unknown[1]) if unknown else ""
            marker = re.search(r"\[(\d{1,6})\]\s*$", gap)
            evidence = int(marker[1]) if marker else None
        if not law and result and re.fullmatch(r"[\s、，,和与及或至]+", gap):
            law = result[-1].law
        result.append(Mention(re.sub(r"\s+", "", match[0]), key, law, evidence))
    return result
