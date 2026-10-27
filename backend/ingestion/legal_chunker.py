import re
from datetime import datetime

from ingestion.legal_preprocess import (
	INLINE_ARTICLE_BREAK_PATTERN,
	LINE_ARTICLE_PATTERN,
	LINE_CHAPTER_PATTERN,
	LINE_PART_PATTERN,
	LINE_SECTION_PATTERN,
)

# 结构标题匹配（多行模式）。
PART_PATTERN = re.compile(r"(?m)^第[一二三四五六七八九十百千零〇0-9]+编\s*[^\n]*$")
CHAPTER_PATTERN = re.compile(r"(?m)^第[一二三四五六七八九十百千零〇0-9]+章\s*[^\n]*$")
SECTION_PATTERN = re.compile(r"(?m)^第[一二三四五六七八九十百千零〇0-9]+节\s*[^\n]*$")
ARTICLE_PATTERN = re.compile(r"第[一二三四五六七八九十百千零〇0-9]+\s*条")
ARTICLE_LINE_EXTRACT_PATTERN = re.compile(r"^(第[一二三四五六七八九十百千零〇0-9]+\s*条)[\s　]+(.*)$")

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


def _last_match_text(pattern: re.Pattern, text: str):
	matches = list(pattern.finditer(text))
	if not matches:
		return None
	return matches[-1].group(0).strip()


def _all_match_texts(pattern: re.Pattern, text: str):
	return [m.group(0).strip() for m in pattern.finditer(text)]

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

		article_match = ARTICLE_LINE_EXTRACT_PATTERN.match(line)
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
def build_chunks_from_article_units(article_units: list[dict], max_chars: int, overlap_articles: int = 0):
	"""按条合并 chunk，且严格不跨章、不跨节。"""
	if not article_units:
		return [], []

	chunks = []
	metadata_list = []
	now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

	chapter_end_map = {}
	for u in article_units:
		if u["chapter"] and u["article_no"]:
			chapter_end_map[u["chapter"]] = u["article_no"]

	scoped_groups = {}
	scoped_order = []
	for u in article_units:
		chapter_key = u["chapter"] or "__UNKNOWN_CHAPTER__"
		section_key = u["section"] or "__NO_SECTION__"
		scope_key = (chapter_key, section_key)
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
						"article_end": chapter_end_map.get(first["chapter"], last["article_no"]),
						"chunk_article_end": last["article_no"],
						"article_piece": piece_index,
						"article_piece_total": piece_total,
					}
				)
				chunks.append(piece_text)

			next_i = end - overlap_articles
			i = next_i if next_i > start else start + 1

	return chunks, metadata_list

# 提取每章末条号，供后续构建元数据使用
def extract_chapter_article_end_map(cleaned_text: str):
	"""提取每一章对应的末条条号。"""
	chapter_end_map = {}
	current_chapter = ""

	for raw_line in cleaned_text.split("\n"):
		line = raw_line.strip()
		if not line:
			continue

		if LINE_CHAPTER_PATTERN.match(line):
			current_chapter = line
			continue

		if not current_chapter:
			continue

		article_list = _all_match_texts(ARTICLE_PATTERN, line)
		if article_list:
			chapter_end_map[current_chapter] = article_list[-1]

	return chapter_end_map

#构建元数据
def build_legal_chunk_metadata(
	chunks: list[str],
	source: str,
	operator: str,
	chapter_article_end_map: dict[str, str] | None = None,
):
	"""为每个 chunk 构建法律层级元数据（历史兼容路径）。"""
	now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
	chapter_article_end_map = chapter_article_end_map or {}
	state = {"part": None, "chapter": None, "section": None, "article_no": None}

	metadata_list = []
	for chunk in chunks:
		part = _last_match_text(PART_PATTERN, chunk)
		chapter = _last_match_text(CHAPTER_PATTERN, chunk)
		section = _last_match_text(SECTION_PATTERN, chunk)
		article_list = _all_match_texts(ARTICLE_PATTERN, chunk)

		if part:
			state["part"] = part
			state["chapter"] = ""
			state["section"] = ""
		if chapter:
			state["chapter"] = chapter
			state["section"] = ""
		if section:
			state["section"] = section
		if article_list:
			state["article_no"] = article_list[-1]

		chapter_value = state["chapter"] or ""
		chunk_article_end = article_list[-1] if article_list else ""
		chapter_article_end = chapter_article_end_map.get(chapter_value, "")

		metadata = {
			"source": source,
			"create_time": now,
			"operator": operator,
			"part": state["part"] or "",
			"chapter": chapter_value,
			"section": state["section"] or "",
			"article_no": article_list[0] if article_list else (state["article_no"] or ""),
			"article_end": chapter_article_end or chunk_article_end,
			"chunk_article_end": chunk_article_end,
		}
		metadata_list.append(metadata)

	return metadata_list


__all__ = [
	"parse_legal_article_units",
	"build_chunks_from_article_units",
	"split_long_article",
	"extract_chapter_article_end_map",
	"build_legal_chunk_metadata",
]
