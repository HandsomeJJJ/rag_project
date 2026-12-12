"""逐行保留正文前的有效层级，兼容文件首行及全角空白。"""

import re

DIGITS = r"[一二三四五六七八九十百千零〇0-9]+"
ARTICLE = rf"第{DIGITS}[^\S\n]*条(?:之{DIGITS})?"
LINE_PART_PATTERN = re.compile(rf"^第{DIGITS}编")
LINE_CHAPTER_PATTERN = re.compile(rf"^第{DIGITS}章")
LINE_SECTION_PATTERN = re.compile(rf"^第{DIGITS}节")
LINE_ARTICLE_PATTERN = re.compile(rf"^({ARTICLE})(?:\s+|$)(.*)$")
# 仅在句末分开粘连标题，避免正文中“依据第十条 规定”误切。
INLINE_ARTICLE_BREAK_PATTERN = re.compile(rf"(?<=[。！？])({ARTICLE})(?=[^\S\n])")


def preprocess_legal_text(text: str) -> str:
    context = ["", "", ""]
    body = []
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"目\s*录", line):
            continue
        if not body:
            if LINE_PART_PATTERN.match(line):
                context = [line, "", ""]
            elif LINE_CHAPTER_PATTERN.match(line):
                context[1:] = [line, ""]
            elif LINE_SECTION_PATTERN.match(line):
                context[2] = line
            elif LINE_ARTICLE_PATTERN.match(line):
                body.extend(filter(None, context))
                body.append(line)
            continue
        if line != "中华人民共和国刑法":
            body.append(line)
    return "\n".join(body)
