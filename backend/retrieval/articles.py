"""索引与溯源共用法名和条号解析，条与条之一是不同的键。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from langchain_core.documents import Document

from ingestion.legal_preprocess import ARTICLE, DIGITS

CN_DIGITS = dict(zip("零一二三四五六七八九〇", [*range(10), 0]))
CN_MULTIPLIERS = {"十": 10, "百": 100, "千": 1000}
TITLE = re.compile(rf"(?m)^({ARTICLE})(?=\s|$)")
NUMBER = re.compile(rf"第\s*({DIGITS})\s*条(?:\s*之\s*({DIGITS}))?")
RANGE_JOIN = r"(?:至|到|[-~～—–－]+)"
_SHORT_RANGE = re.compile(
    rf"第\s*({DIGITS})\s*(?:条(之{DIGITS})?)?\s*{RANGE_JOIN}\s*第?\s*({DIGITS})\s*条"
)
_SHORT_LIST = re.compile(
    rf"第\s*{DIGITS}(?:\s*条)?(?:\s*、\s*第?\s*{DIGITS}(?:\s*条)?)*(?:\s*、\s*第?\s*{DIGITS}\s*条)"
)
_ALIASES = {
    "最高人民法院关于审理劳动争议案件适用法律问题的解释（二）": "劳动争议司法解释（二）",
    "劳动争议司法解释二": "劳动争议司法解释（二）",
}
# 即使本库未收录，也应能识别用户明确指定的常见法律，避免误命中短名称。
COMMON_NAMES = {
    "刑法",
    "劳动法",
    "教育法",
    "民法典",
    "劳动合同法",
    "合同法",
    "社会保险法",
    "义务教育法",
    "职业教育法",
    "高等教育法",
    "学前教育法",
    "民办教育促进法",
    "劳动争议调解仲裁法",
    "劳动合同法实施条例",
    "工伤保险条例",
    "公司法",
    "食品安全法",
    "专利法",
    "著作权法",
    "行政处罚法",
    "工会法",
    "宪法",
    "民事诉讼法",
    "刑事诉讼法",
    "行政诉讼法",
    "治安管理处罚法",
    "未成年人保护法",
    "消费者权益保护法",
    "婚姻法",
    "道路交通安全法",
    "个人信息保护法",
    *_ALIASES,
    *_ALIASES.values(),
}
# 裸法名前允许的常见引导词。其他紧邻的汉字可能是更长法名的一部分。
_LEAD = re.compile(
    r"(?:中华人民共和国|中国|我国|请问|问|请|查询|查阅|查查|查看|查|查下|看看|看|"
    r"介绍|知道|了解|解释|分析|对比|比较|说说|读|读懂|学习|引用|一下|中的|根据|依据|"
    r"摘录|调出|列出|复述|说明|找|找到|给我|给出|阅读|换成|改成|确认|定位|核对|过|库中|库里的|依据的|参照|"
    r"年版|修订版|修正版|年修订|年修正|年颁布的|年施行的|年修订的|年修正的|版的|本地|阅读|换为|"
    r"按照|按|依照|依|适用|违反|涉及|遵守|符合|关于|规定在|在|参考|与|和|及|或|还有|"
    r"适用于|现行|最新|新修订的|修订的|还是|对照|新版|旧版|现行的|是|为|讲讲|讲解)$"
)
SOURCE_ALIASES = {"Edu_Law.txt": "教育法", "Labor_Law.txt": "劳动法"}
ArticleKey = tuple[int, int]


def cn_number_to_int(text: str) -> int | None:
    raw = str(text or "").strip()
    if not raw or len(raw) > 12:
        return None
    if raw.isdigit():
        return int(raw)
    if all(c in CN_DIGITS for c in raw):
        return int("".join(str(CN_DIGITS[c]) for c in raw))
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
    return (main, sub) if main and (not match[2] or sub) else None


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
    name = name.strip("《》 \t\n").removeprefix("中华人民共和国")
    name = name.replace("(二)", "（二）")
    return _ALIASES.get(name, name)


def law_name(source: str, raw: str = "") -> str:
    heading = raw.lstrip("\ufeff \r\n\t　").partition("\n")[0].strip()
    if short_name(heading) in COMMON_NAMES:
        return short_name(heading)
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


def article_slice(doc: Document, key: ArticleKey) -> Document:
    """裁出指定条，保留原块 ID。长条分片不拼接，防止丢失分片溯源。"""
    offsets = article_offsets(doc)
    if len(offsets) <= 1:
        return doc
    start = offsets[key]
    end = min((i for i in offsets.values() if i > start), default=len(doc.page_content))
    body = doc.page_content[start:end].strip()
    title = TITLE.match(body)[1]
    return doc.model_copy(
        update={
            "page_content": body,
            "metadata": {
                **doc.metadata,
                "chunk_id": doc_identity(doc),
                "article_no": title,
                "chunk_article_end": title,
            },
        }
    )


@lru_cache(maxsize=32)
def _law_pattern(known: frozenset[str]) -> re.Pattern:
    names = sorted(COMMON_NAMES | {s for s in known if len(s) > 1}, key=len, reverse=True)
    bare = "|".join(map(re.escape, names))
    return re.compile(rf"《([^《》\n]+)》|(?:中华人民共和国)?(?:{bare})")


def _entities(text: str, names: set[str]):
    """保留完整裸法名与文本位置。不能把未收录的长法名认作已知短法名。"""
    last = 0
    for match in _law_pattern(frozenset(names)).finditer(text):
        start, end = match.span()
        if not match[1] and not match[0].startswith("中华人民共和国"):
            before = text[max(last, start - 64) : start]
            prefix = re.search(r"[\u4e00-\u9fff]+$", before)
            if prefix and not _LEAD.search(before):
                start -= len(prefix[0])
        yield start, end, short_name(text[start:end])
        last = end


def _clean(text: str) -> str:
    return re.sub(r"[*_`#|]", "", text).replace("(二)", "（二）")


def normalize_ranges(text: str) -> str:
    """补齐“第十至十五条”“第1、2、3条”等写法，保留每个原始条号。"""
    text = _SHORT_LIST.sub(
        lambda match: "、".join(f"第{n}条" for n in re.findall(DIGITS, match[0])), text
    )
    return _SHORT_RANGE.sub(r"第\1条\2至第\3条", text)


def explicit_laws(text: str, known_names: set[str] | None = None) -> list[str]:
    """按出现顺序提取显式法名，供检索范围和追问消歧共用。"""
    text = _clean(text)
    laws = list(dict.fromkeys(law for _, _, law in _entities(text, known_names or set())))
    if not laws:
        # 名录以外的裸法名也不能因缺库而沿用追问上文的另一部法。
        candidate = re.search(
            r"([\u4e00-\u9fff]{1,64}(?:法典|法|条例))(?=的?第|全文|原文|怎么规定|有哪些规定|规定了|[？?。]?$)",
            text,
        )
        if candidate:
            raw = candidate[1]
            if not raw.endswith(
                (
                    "合法",
                    "违法",
                    "犯法",
                    "方法",
                    "办法",
                    "做法",
                    "说法",
                    "看法",
                    "想法",
                    "本法",
                    "法律法规",
                )
            ):
                laws.append(short_name(raw))
    return laws


@dataclass(frozen=True)
class Mention:
    token: str
    key: ArticleKey
    law: str
    evidence: int | None
    range_end: bool = False


def mentions(text: str, known_names: set[str]) -> list[Mention]:
    """支持 [1]《劳动法》第1条、第二条，以及无书名号的法名和省略写法的区间。"""
    text = normalize_ranges(_clean(text))
    result = []
    end = 0
    for match in NUMBER.finditer(text):
        key = article_key(match[0])
        gap, end = text[end : match.start()], match.end()
        if not key:
            continue
        law = ""
        ids = set()
        # 允许法名前后的证据编号。矛盾编号不能作为唯一依据。
        entities = list(_entities(gap, known_names))
        if entities:
            start, stop, name = entities[-1]
            after = re.fullmatch(r"\s*(?:\[(\d{1,6})\]\s*)?(?:中的|的|中)?\s*", gap[stop:])
            if after:
                law = name
                gap = gap[:start]
                if after[1]:
                    ids.add(int(after[1]))
        if not law:
            unknown = re.search(r"([\u4e00-\u9fff]{1,64}(?:法|条例|办法|法典))\s*的?\s*$", gap)
            if unknown:
                law = short_name(unknown[1])
                gap = gap[: unknown.start()]
        marker = re.search(r"\[(\d{1,6})\]\s*$", gap)
        if marker:
            ids.add(int(marker[1]))
            gap = gap[: marker.start()]
        evidence = 0 if len(ids) > 1 else next(iter(ids), None)
        range_end = bool(result and re.fullmatch(RANGE_JOIN, gap.strip()))
        if not law and result and (range_end or re.fullmatch(r"[\s、，,和与及或]+", gap)):
            law = result[-1].law
        result.append(Mention(re.sub(r"\s+", "", match[0]), key, law, evidence, range_end))
    return result
