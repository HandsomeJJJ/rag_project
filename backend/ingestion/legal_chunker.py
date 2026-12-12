import re
from datetime import datetime

from ingestion.legal_preprocess import (
    INLINE_ARTICLE_BREAK_PATTERN,
    LINE_ARTICLE_PATTERN,
    LINE_CHAPTER_PATTERN,
    LINE_PART_PATTERN,
    LINE_SECTION_PATTERN,
)

# 条内"款/项"标记：（一）…、1.…、以及中文序号加顿号。
ARTICLE_ITEM_PATTERN = re.compile(r"^\s*(?:（[一二三四五六七八九十]+）|\([0-9]+\)|[0-9]+[\.、])")


# 把一个超过上限的长条按款项切成若干片，返回 (文本, 片序号, 总片数)。
def split_long_article(text: str, max_chars: int):
    """超长条的二级切分：优先按款项标记切，标记不足时按句号兜底。"""
    if len(text) <= max_chars:
        return [(text, 1, 1)]

    lines = [line for line in text.split("\n") if line.strip()]
    segments: list[str] = []
    current: list[str] = []
    for line in lines:
        if ARTICLE_ITEM_PATTERN.match(line) and current:
            segments.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        segments.append("\n".join(current))

    # 没有款项标记时，退化为按句子边界累加。
    if len(segments) <= 1:
        segments = re.split(r"(?<=。)", text)
        segments = [seg for seg in segments if seg.strip()]
    if len(segments) <= 1:
        # 极端情况：既无标记也无句号，按上限硬切保证不越界。
        pieces = [text[i : i + max_chars] for i in range(0, len(text), max_chars)]
        total = len(pieces)
        return [(piece, idx + 1, total) for idx, piece in enumerate(pieces)]

    pieces: list[str] = []
    buffer = ""
    for seg in segments:
        candidate = f"{buffer}\n{seg}" if buffer else seg
        if buffer and len(candidate) > max_chars:
            pieces.append(buffer)
            buffer = seg
        else:
            buffer = candidate
    if buffer:
        pieces.append(buffer)

    # 单个片段仍超限（某一项特别长）时，对它再做一次硬切。
    final: list[str] = []
    for piece in pieces:
        if len(piece) <= max_chars:
            final.append(piece)
        else:
            final.extend([piece[i : i + max_chars] for i in range(0, len(piece), max_chars)])

    total = len(final)
    return [(piece, idx + 1, total) for idx, piece in enumerate(final)]


# 将法律正文解析为按“条”组织的结构化单元。
def parse_legal_article_units(cleaned_text: str):
    """将法律正文解析为按“条”组织的结构化单元。"""
    # 把在句子中间、没有换行的法条标题，强制换新行。
    normalized_text = INLINE_ARTICLE_BREAK_PATTERN.sub(r"\n\1", cleaned_text)

    units = []
    state = {"part": "", "chapter": "", "section": ""}
    current = None

    # 遇到新的“条”时，把之前的单元（如果有）收尾，并开启新单元。
    def flush_current():
        if not current:
            return
        content = "\n".join(current["lines"]).strip()
        if not content:
            return
        units.append(
            {
                "part": current["part"],
                "chapter": current["chapter"],
                "section": current["section"],
                "article_no": current["article_no"],
                "text": content,
            }
        )

    # 按行扫描，构建结构化的“条”单元。
    for raw_line in normalized_text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        if line in ("附则", "附 则"):
            flush_current()
            current = None
            state.update(part="", chapter="附则", section="")
            continue
        if re.match(r"^第[一二三四五六七八九十]+分编\s", line):
            flush_current()
            current = None
            part = state["part"].split(" · ")[0]
            state.update(part=f"{part} · {line}" if part else line, chapter="", section="")
            continue
        if LINE_PART_PATTERN.match(line):
            state["part"] = line
            state["chapter"] = ""
            state["section"] = ""
            continue
        if LINE_CHAPTER_PATTERN.match(line):
            state["chapter"] = line
            state["section"] = ""
            continue
        if LINE_SECTION_PATTERN.match(line):
            state["section"] = line
            continue

        article_match = LINE_ARTICLE_PATTERN.match(line)
        if article_match:
            flush_current()
            article_no = article_match.group(1).strip()
            remain = article_match.group(2).strip()
            current = {
                "part": state["part"],
                "chapter": state["chapter"],
                "section": state["section"],
                "article_no": article_no,
                "lines": [line] if remain else [article_no],
            }
            continue

        if current is not None:
            current["lines"].append(line)

    flush_current()
    return units


# 按条合并 chunk，且严格不跨章、不跨节。
def build_chunks_from_article_units(
    article_units: list[dict], max_chars: int, overlap_articles: int = 0
):
    """按条合并 chunk，且严格不跨章、不跨节。"""
    if not article_units:
        return [], []

    chunks = []
    metadata_list = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    chapter_end_map = {}
    for u in article_units:
        if u["chapter"] and u["article_no"]:
            chapter_end_map[u["part"], u["chapter"]] = u["article_no"]

    scoped_groups = {}
    scoped_order = []
    for u in article_units:
        chapter_key = u["chapter"] or "__UNKNOWN_CHAPTER__"
        section_key = u["section"] or "__NO_SECTION__"
        scope_key = (u["part"], chapter_key, section_key)
        if scope_key not in scoped_groups:
            scoped_groups[scope_key] = []
            scoped_order.append(scope_key)
        scoped_groups[scope_key].append(u)

    for scope_key in scoped_order:
        units = scoped_groups[scope_key]
        i = 0
        n = len(units)

        while i < n:
            start = i
            end = i
            current_len = 0

            while end < n:
                t = units[end]["text"]
                add_len = len(t) + (1 if current_len > 0 else 0)
                if current_len > 0 and current_len + add_len > max_chars:
                    break
                current_len += add_len
                end += 1
                if current_len >= max_chars:
                    break

            if end == start:
                end = start + 1

            selected = units[start:end]
            chunk_text = "\n".join([u["text"] for u in selected]).strip()
            first = selected[0]
            last = selected[-1]

            # 单条超上限时按款/项切成多片，片内仍保持同一条号与同一章节归属。
            pieces = (
                split_long_article(chunk_text, max_chars)
                if len(selected) == 1 and len(chunk_text) > max_chars
                else [(chunk_text, 1, 1)]
            )

            for piece_text, piece_index, piece_total in pieces:
                metadata_list.append(
                    {
                        "source": "",
                        "create_time": now,
                        "operator": "",
                        "part": first["part"],
                        "chapter": first["chapter"],
                        "section": first["section"],
                        "article_no": first["article_no"],
                        "article_end": chapter_end_map.get(
                            (first["part"], first["chapter"]), last["article_no"]
                        ),
                        "chunk_article_end": last["article_no"],
                        "article_piece": piece_index,
                        "article_piece_total": piece_total,
                    }
                )
                chunks.append(piece_text)

            next_i = end - overlap_articles
            i = next_i if next_i > start else start + 1

    return chunks, metadata_list
