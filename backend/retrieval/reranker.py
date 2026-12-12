"""Cross-encoder 精排：对 RRF 候选做二次排序，失败时保持原顺序。

设计约束：精排是**增强项**，不能成为单点故障。任何异常（无密钥、网络失败、
返回结构变化、超时）都记录一次并原样返回 RRF 结果，调用方行为不变。
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Sequence
from urllib.parse import urlparse

import requests
from langchain_core.documents import Document

from core import config

logger = logging.getLogger(__name__)

DEFAULT_RERANK_URL = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"

RerankFn = Callable[[str, list[Document], int], list[Document]]


def rerank_endpoint() -> str:
    explicit = os.getenv("DASHSCOPE_RERANK_URL", "").strip()
    if explicit:
        return explicit
    base = os.getenv("DASHSCOPE_BASE_URL", "").strip()
    if base:
        parsed = urlparse(base)
        if parsed.scheme and parsed.netloc:
            return (
                f"{parsed.scheme}://{parsed.netloc}/api/v1/services/rerank/text-rerank/text-rerank"
            )
    return DEFAULT_RERANK_URL


def _parse_results(payload: object, total: int) -> list[tuple[int, float]]:
    """把 DashScope 返回体归一化成 (原始下标, 分数) 序列。

    兼容 output.results 与顶层 results 两种拼法。
    """
    if not isinstance(payload, dict):
        return []
    container = payload.get("output") if isinstance(payload.get("output"), dict) else payload
    raw = container.get("results") if isinstance(container, dict) else None
    if not isinstance(raw, list):
        return []

    scored: list[tuple[int, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        score = item.get("relevance_score", item.get("score"))
        if index is None:
            continue
        try:
            idx = int(index)
            value = float(score)
        except (TypeError, ValueError, OverflowError):
            continue
        if 0 <= idx < total and math.isfinite(value):
            scored.append((idx, value))
    return scored


def rerank_documents(
    query: str,
    docs: Sequence[Document],
    top_n: int,
    model: str | None = None,
    timeout: float | None = None,
) -> list[Document]:
    """按相关性重排；任何异常返回原顺序的前 top_n 条。"""
    candidates = list(docs)
    if top_n <= 0 or len(candidates) <= 1:
        return candidates[: max(1, top_n)]

    api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        logger.warning("未配置 DASHSCOPE_API_KEY，跳过精排")
        return candidates[:top_n]

    body = {
        "model": model or config.rerank_model,
        "input": {"query": query, "documents": [doc.page_content for doc in candidates]},
        "parameters": {"return_documents": False, "top_n": len(candidates)},
    }
    try:
        response = requests.post(
            rerank_endpoint(),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout or config.rerank_timeout,
        )
        response.raise_for_status()
        scored = _parse_results(response.json(), len(candidates))
    except Exception as exc:
        logger.warning("精排调用失败，保持 RRF 顺序 (%s)", type(exc).__name__)
        return candidates[:top_n]

    if not scored:
        logger.warning("精排返回无法解析，保持 RRF 顺序")
        return candidates[:top_n]

    ranked = sorted(scored, key=lambda pair: pair[1], reverse=True)
    seen: set[int] = set()
    ordered_indexes: list[int] = []
    score_by_index: dict[int, float] = {}
    for idx, score in ranked:
        if idx in seen:
            continue
        seen.add(idx)
        ordered_indexes.append(idx)
        score_by_index[idx] = score
    # API 少返回的下标补在尾部，避免静默丢证据。
    ordered_indexes.extend(i for i in range(len(candidates)) if i not in seen)

    annotated: list[Document] = []
    for idx in ordered_indexes:
        metadata = dict(candidates[idx].metadata or {})
        if idx in score_by_index:
            metadata["rerank_score"] = round(score_by_index[idx], 6)
        annotated.append(Document(page_content=candidates[idx].page_content, metadata=metadata))
    return annotated[:top_n]


def build_rerank_fn() -> RerankFn | None:
    """按配置返回精排函数；关闭时返回 None，检索层据此跳过精排阶段。"""
    if not bool(getattr(config, "rerank_enabled", False)):
        return None

    def _fn(query: str, docs: list[Document], top_n: int) -> list[Document]:
        return rerank_documents(query, docs, top_n)

    _fn.requires_api_key = True
    return _fn
