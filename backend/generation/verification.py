"""离线逐句检查可复核的矛盾和缺口。规则未报错不能证明整份法律意见正确。"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from generation.citations import extract_citations
from retrieval.articles import NUMBER, article_key, cn_number_to_int, mentions

ISSUES = {
    "outside_scope": "我可以协助查询法律条文和分析相关争议。请补充你想了解的法律问题。",
    "unknown_law": "知识库尚未收录所问法规。请核对完整法名，或补充对应版本的原文。",
    "missing_article": "指定条号在这份资料中缺失，请核对法名、条号和修订版本。",
    "ambiguous_law": "请说明要查哪部法律，例如“《劳动法》第38条”。",
    "ambiguous_version": "无法确定适用版本，请补充法规名称和修订年份。",
    "invalid_range": "无法识别条文范围，请在同一部法律中按从小到大的顺序指定起止条号。",
    "no_evidence": "本地资料不足以支持可靠结论。请补充涉及的法规、具体事项或争议焦点。",
    "truncated": "资料超过本次展示范围，仅列出部分内容。可缩小条号范围继续查询。",
}
_QUANTITY = re.compile(
    r"(百分之)?([0-9]+(?:\.\d+)?|[一二三四五六七八九十百千零〇两]+)(个月|小时|工作日|日|天|年|月|周|元|倍|%|％)?"
)
_MARK = re.compile(r"\[([0-9]{1,6})\]")
_POSITION = re.compile(r"(?:\[[0-9]+\])?《[^》\n]+》")
_OPPOSITES = (("可以", "不得"), ("应当", "无需"), ("有权", "无权"), ("必须", "不必"))


def _quantities(text):
    result = {}
    for m in _QUANTITY.finditer(NUMBER.sub("", text)):
        unit = "%" if m[1] else m[3]
        if not unit:
            continue
        raw = m[2].replace("两", "二")
        value = cn_number_to_int(raw) if not raw.isascii() else raw.lstrip("0") or "0"
        if value is not None:
            result[str(value), {"％": "%", "天": "日", "个月": "月"}.get(unit, unit)] = m[0]
    return result


def _sentence_warnings(answer, refs):
    names = {item["law_name"] for item in refs}
    for sentence in re.split(r"[。！？；\n]", answer):
        claimed = mentions(sentence, names)
        evidence = [
            item
            for item in refs
            if any(
                article_key(item["article"]) == m.key
                and (not m.law or item["law_name"] == m.law)
                and (m.evidence is None or item["evidence_index"] == m.evidence)
                for m in claimed
            )
        ]
        statement = NUMBER.sub("", _POSITION.sub("", _MARK.sub("", sentence))).strip("** ：，、")
        if not evidence:
            if len(statement) > 5 and re.search(
                "必须|应当|不得|依法有权|一律|最高可判|法定期限", statement
            ):
                yield "有结论未逐句标明对应法条，请核对适用条件。"
            continue
        body = "\n".join(item["text"] or item["preview"] for item in evidence)
        label = "、".join(dict.fromkeys(f"《{r['law_name']}》{r['article']}" for r in evidence))
        numbers = _quantities(body)
        for key, phrase in _quantities(statement).items():
            if key not in numbers:
                yield f"请复核“{phrase}”，在所引{label}中未找到相同数值和单位。"
        for quote in re.findall("“([^”]{6,})”", statement):
            if "".join(quote.split()) not in "".join(body.split()):
                yield f"{label}的引文与已检索原文未完全匹配。"
        for a, b in _OPPOSITES:
            for x, y in ((a, b), (b, a)):
                for tail in re.findall(x + r"([\u4e00-\u9fff]{2,6})", statement):
                    if y + tail in body and x + tail not in body:
                        yield f"回答中的“{x}{tail}”与{label}表述可能相反，请核对。"
        # 低字面重合是复核线索，不将合理改述自动判成错误。
        words = re.findall(r"[\u4e00-\u9fff]+", statement)
        pairs = {w[i : i + 2] for w in words for i in range(len(w) - 1)}
        if len(pairs) >= 6 and not any(pair in body for pair in pairs):
            yield f"有陈述与所引{label}缺少直接对应，请展开原文核对。"


def official_links(result):
    try:
        items = json.loads(result).get("results", [])
    except (ValueError, TypeError, AttributeError):
        return []
    links = []
    for doc in items if isinstance(items, list) else []:
        if not isinstance(doc, dict):
            continue
        url = doc.get("url")
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme == "https"
                and not parsed.username
                and (parsed.hostname or "").endswith((".gov.cn", ".court.gov.cn", ".npc.gov.cn"))
            ):
                links.append({"title": str(doc.get("title") or parsed.hostname)[:120], "url": url})
        except ValueError:
            continue
    return links[:8]


def verify(answer, docs, *, warnings=(), links=(), verbatim=False):
    payload = extract_citations(answer, docs)
    refs = payload["cited"]
    notes = list(warnings)
    if docs and not refs:
        notes.append("回答未能定位到具体条文，关键结论仍需核实。")
    if any(int(m[1]) < 1 or int(m[1]) > len(docs) for m in _MARK.finditer(answer)):
        notes.append("回答含不存在的证据编号。")
    if any(item["status"] == "历史版本" for item in refs):
        notes.append("引用了历史版本，请按事件时间核对适用条文。")
    if any(item["status"] == "时效待核实" for item in refs):
        notes.append("部分资料的适用时间尚未核实。")
    if not verbatim:
        notes.extend(_sentence_warnings(answer, refs))
    payload["warnings"] = list(dict.fromkeys(notes))[:10]
    payload["links"] = list({v["url"]: v for v in links}.values())[:8]
    return payload
