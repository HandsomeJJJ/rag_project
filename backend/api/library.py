"""只在当前用户可检索的已发布快照上浏览，按条合并长文分片。"""

from __future__ import annotations

import re

from ingestion.versions import source_metadata
from retrieval.articles import TITLE, article_key, article_offsets, law_of, short_name
from retrieval.neighbor_expansion import article_order


class Library:
    def __init__(self, snapshot):
        self.key = snapshot.key
        laws, entries = {}, {}
        for doc in sorted(snapshot.docs, key=article_order):
            meta = doc.metadata
            law = law_of(doc)
            identity = (law, meta.get("source", ""), meta.get("version", ""))
            info = laws.setdefault(
                identity, {"law_name": law, **source_metadata(meta), "article_count": 0}
            )
            offsets = list(article_offsets(doc).items())
            for index, (number, start) in enumerate(offsets):
                end = offsets[index + 1][1] if index + 1 < len(offsets) else len(doc.page_content)
                text = doc.page_content[start:end].strip()
                key = (*identity, number)
                if key in entries:
                    if meta.get("article_piece", 1) > 1:
                        entries[key]["text"] += "\n" + text
                    continue
                match = TITLE.match(text)
                entries[key] = dict(
                    law_name=law,
                    source=identity[1],
                    version=identity[2],
                    article=match[1] if match else meta.get("article_no", ""),
                    chapter=meta.get("chapter", ""),
                    section=meta.get("section", ""),
                    text=text,
                )
                info["article_count"] += 1
        self.laws = sorted(
            laws.values(), key=lambda x: (x["status"] == "历史版本", x["law_name"], x["source"])
        )
        self.rows = sorted(
            entries.items(), key=lambda row: (laws[row[0][:3]]["status"] == "历史版本", row[0])
        )

    def search(self, source, version, q, offset, limit):
        q = q.strip()
        if q.isdecimal():
            q = f"第{q}条"
        match = re.fullmatch(r"(.*?)\s*(第\s*[^条]{1,16}条(?:之\S+)?)", q)
        number = article_key(match[2]) if match else None
        law = short_name(match[1]) if match else ""
        needle = short_name(q).lower()
        items, total = [], 0
        for (name, filename, digest, key), item in self.rows:
            if (source and source != filename) or (version and version != digest):
                continue
            if number:
                if number != key or (law and law != name):
                    continue
            elif needle and not any(
                needle in item[field].lower()
                for field in ("law_name", "text", "chapter", "section")
            ):
                continue
            if offset <= total < offset + limit:
                items.append(item)
            total += 1
        return {"total": total, "items": items}
