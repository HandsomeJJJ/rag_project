"""只给可识别的内容标识补旧版元数据。上传者自述的修订日期不会被视为官方核验。"""

import re
import unicodedata
from datetime import date

_LEGACY = {
    "53d50eb6825442242a7d5080a255f4c7b559e786077df646ebfe98fb92fc12b1": "2018-12-29",
    "0cbd70cf508dc46521b840bf4b3f92dc720a0b5c694b25bda37db861724534c1": "2021-04-29",
    "2af23b8cd7606f131501fbc91e9a2cf31cb2b0620b964f9811d0e4861caba703": "1997-03-14",
}


def declared_dates(raw):
    header = re.split(
        r"目\s*录|第[0-9一二三四五六七八九十]+(?:章|编|条)",
        unicodedata.normalize("NFKC", raw[:3500]),
        maxsplit=1,
    )[0]
    info = {}
    for m in re.finditer(r"(\d{4})年(\d{1,2})月(\d{1,2})日", header):
        try:
            stamp = date(*map(int, m.groups())).isoformat()
        except ValueError:
            continue
        kind = (
            "effective_date"
            if re.match(r"\s*起?(?:施行|实施|生效)", header[m.end() :])
            else "revision_date"
        )
        info[kind] = stamp
    if info.get("revision_date") == "1997-03-14" and "中华人民共和国刑法" in header:
        info["status"] = "历史版本"
    return info


def backfill(meta):
    value = _LEGACY.get(meta.get("version"))
    if value:
        meta.setdefault("revision_date", value)
        if value == "1997-03-14":
            meta.setdefault("status", "历史版本")


def source_metadata(meta):
    return {
        "source": meta.get("source", ""),
        "version": meta.get("version", ""),
        "revision_date": meta.get("revision_date", ""),
        "effective_date": meta.get("effective_date", ""),
        "source_url": meta.get("source_url", ""),
        "status": meta.get("status", "时效待核实"),
    }
