"""先处理法名、条号等确定信息，再把独立诉求交给相同的检索器。"""

from __future__ import annotations

import re
from itertools import zip_longest

from langchain_core.documents import Document
from langchain_core.messages import BaseMessage

from retrieval.articles import NUMBER, doc_identity, explicit_laws, normalize_ranges

# 仅用于识别不同诉求，不据此推断事实或法律结论。
_TOPICS = (
    r"欠薪|拖欠|克扣|工资|薪资|报酬",
    r"加班|工时|休息|休假|工作时间",
    r"辞退|解雇|开除|裁员|离职|解除|辞职",
    r"仲裁|诉讼|起诉|维权",
    r"社保|保险|工伤",
    r"试用|书面|入职|签订|签合同",
    r"赔偿|补偿|违约金",
    r"入学|招生|学籍|录取",
    r"学费|资助|奖学金",
)


def _context_laws(history: list[BaseMessage], known_names: set[str]) -> list[str]:
    # 优先最近一轮的用户原话。回答如果涉及多法，不能随意选第一部。
    reply = []
    for msg in reversed(history[-6:]):
        names = explicit_laws(str(msg.content), known_names)
        if msg.type == "human":
            if names or reply:
                return names or reply
            if not NUMBER.search(str(msg.content)):
                break
        elif msg.type == "ai":
            reply = names
    return []


_EDITION = re.compile(r"(?<!\d)\d{4}\s*年?\s*(?:修正|修订|版|发布|颁布|通过|施行|生效)")


def _prior_version(history, law, known_names):
    for msg in reversed(history[-6:]):
        if msg.type != "human":
            continue
        text = str(msg.content)
        laws = explicit_laws(text, known_names)
        if laws and laws != [law]:
            break
        versions = _EDITION.findall(text)
        if len(versions) == 1:
            return f"（{versions[0]}）"
        if laws or not NUMBER.search(text):
            break
    return ""


def outside_scope(question: str) -> bool:
    # 常见的明确非法律请求；涉及同一事物的纠纷仍然需要检索。
    return bool(
        re.search(
            r"天气|菜谱|食谱|写诗|做蛋糕|种菜|种植|园艺|旅游攻略|股票推荐|写代码|编程教程|汇率|球赛|猜谜|翻译成|算术题|"
            r"(?:写|编写|生成|创作).{0,20}(?:程序|函数|脚本|散文|诗歌|小说|歌曲)|(?:推荐|帮我选).{0,25}(?:手机|电脑|餐厅|景点|电影|歌曲)",
            question,
        )
        and not re.search(
            r"法|条例|规定|赔|合同|侵权|著作权|版权|专利|商标|劳动|休假|加班|诉讼|工作|仲裁|纠纷|违约|责任|违法|犯罪|盗窃|诈骗|工资|权益|补贴|限制|可以吗|维权|保险",
            question,
        )
    )


def plan_questions(question: str, history: list[BaseMessage], known_names: set[str]) -> list[str]:
    if outside_scope(question):
        return []
    q = normalize_ranges(question.strip())
    if NUMBER.search(q):
        if explicit_laws(q, known_names):
            return [q]
        context = _context_laws(history, known_names)
        if len(context) != 1:
            return []
        # 法名紧跟于条号之前，保留原有问题及所有数字。
        suffix = (
            ""
            if _EDITION.search(q) or re.search(r"最新|现在|现行|当前", q)
            else _prior_version(history, context[0], known_names)
        )
        return [NUMBER.sub(lambda m: f"《{context[0]}》{m[0]}", q, count=1) + suffix]
    parts = re.split(r"[，,、。；;！？?!\n]+|同时|并且|而且|另外|还要求|又要求", q)
    requests = []
    seen = set()
    for part in parts:
        part = part.strip()
        topics = {i for i, pattern in enumerate(_TOPICS) if re.search(pattern, part)}
        if not topics - seen:
            continue
        seen.update(topics)
        requests.append(part)
    if len(requests) < 2:
        return [q]
    # 第二个子问以后的省略主语由原始问题在生成阶段补充。
    laws = explicit_laws(q, known_names)
    result = []
    for part in requests[:3]:
        if len(laws) == 1 and laws[0] not in part:
            part = f"《{laws[0]}》{part}"
        result.append(part)
    # 两个诉求时额外保留整句，补足拆句丢掉的行为主体和限制条件。总请求数不超过三次。
    if len(requests) == 2:
        return [q, *result]
    if len(requests) > 3:
        result[-1] = q
    return result


def merge_evidence(groups: list[list[Document]], max_chars: int = 4000) -> list[Document]:
    """按子问轮流取证；同块不同条、长条的不同分片不可互相覆盖。"""
    if len(groups) == 1:
        return groups[0]
    chosen, seen = [], set()
    skipped = False
    for batch in zip_longest(*groups):
        for doc in batch:
            if doc is None:
                continue
            key = (
                doc_identity(doc),
                doc.metadata.get("article_no"),
                doc.metadata.get("article_piece"),
            )
            if key in seen:
                continue
            seen.add(key)
            if len(doc.page_content) > max_chars:
                skipped = True
                continue
            chosen.append(doc)
            max_chars -= len(doc.page_content)
    if skipped and chosen:
        last = chosen[-1]
        chosen[-1] = last.model_copy(
            update={"metadata": {**last.metadata, "evidence_truncated": True}}
        )
    return chosen


def answer_style(question: str, count: int) -> str:
    if count > 1:
        return "按诉求逐项说明依据和下一步。没有证据的事项单列为待核实。"
    if NUMBER.search(question):
        return "先列所问条文与出处，再用简短白话说明适用条件，区分原文与释义。"
    if re.search(r"什么是|含义|区别|定义|什么意思", question):
        return "先用一句话说明概念或差异，再给依据，必要时给简例。"
    if re.search(r"我|公司|怎么办|如何处理|维权|赔偿", question):
        return "分清已知事实、适用条件和可行步骤。缺少决定性事实时，优先追问一至两个关键问题。"
    return "先直接回答，再给依据与必要的例外。简单问题简短回答，避免套用固定段落。"
