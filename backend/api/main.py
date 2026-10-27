from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from core import config
from generation.rag_service import RagService
from ingestion.ingest_service import KnowledgeBaseService
from memory.history_store import (
    delete_history,
    get_history,
    get_session_metadata,
    get_session_updated_at,
    list_session_ids,
    replace_history_message,
    save_history_messages,
    set_auto_session_title,
    set_session_pinned,
    set_session_title,
)

logger = logging.getLogger("rag.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create expensive RAG and ingestion services once per application process."""
    app.state.rag_service = RagService()
    app.state.knowledge_base_service = KnowledgeBaseService()
    yield
    # 释放长驻 MCP 子进程，避免容器里留下僵尸进程。
    try:
        app.state.rag_service.shutdown()
    except Exception:  # pragma: no cover - shutdown best effort
        logger.warning("RagService shutdown failed", exc_info=True)


app = FastAPI(title="Legal RAG API", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",") if origin.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=20000)
    session_id: str | None = None
    regenerate_message_index: int | None = Field(default=None, ge=0)


class RenameSessionRequest(BaseModel):
    title: str = Field(min_length=1, max_length=80)


class PinSessionRequest(BaseModel):
    pinned: bool


class TokenBucket:
    """按来源主机限速；未开启或环境未配置时直接放行。"""

    def __init__(self, rate: float, burst: int):
        self.rate = max(0.1, float(rate))
        self.capacity = max(1, int(burst))
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1, now)
            return True


_rate_limiter = TokenBucket(config.rate_limit_rps, config.rate_limit_burst)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "anonymous"


async def require_token(request: Request) -> None:
    """环境变量设置后才生效的静态令牌鉴权；未设置时保持本机开发零摩擦。"""
    expected = os.getenv(config.api_auth_enabled_env, "").strip()
    if not expected:
        return
    header = request.headers.get("authorization", "")
    api_key = request.headers.get("x-api-key", "")
    provided = header.removeprefix("Bearer ").strip() if header else api_key.strip()
    if not provided or provided != expected:
        raise HTTPException(status_code=401, detail="缺少或错误的访问令牌")


def enforce_rate_limit(request: Request) -> None:
    if not bool(getattr(config, "rate_limit_enabled", False)):
        return
    if not _rate_limiter.allow(_client_key(request)):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


def _session_label(session_id: str) -> str:
    metadata = get_session_metadata(session_id)
    if metadata.get("title"):
        return str(metadata["title"])
    for message in get_history(session_id).messages:
        if message.type == "human" and isinstance(message.content, str):
            return message.content.strip().replace("\n", " ")[:28] or "新会话"
    return "新会话"


def _validate_session_id(session_id: str) -> None:
    if not re.fullmatch(r"chat_[A-Za-z0-9_-]{1,120}", session_id):
        raise HTTPException(status_code=422, detail="session_id 格式无效")


def _require_session(session_id: str) -> None:
    _validate_session_id(session_id)
    if session_id not in list_session_ids():
        raise HTTPException(status_code=404, detail="会话不存在")


def _trace(metrics: dict[str, Any]) -> None:
    if not bool(getattr(config, "request_trace_enabled", True)):
        return
    logger.info("RAG_TRACE %s", json.dumps(metrics, ensure_ascii=False))


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/sessions", dependencies=[Depends(require_token)])
async def sessions() -> list[dict[str, Any]]:
    try:
        return [
            {
                "session_id": sid,
                "title": _session_label(sid),
                "pinned": bool(get_session_metadata(sid).get("pinned", False)),
                "updated_at": datetime.fromtimestamp(
                    get_session_updated_at(sid), timezone.utc
                ).isoformat(),
                "messages": [
                    {"role": "user" if msg.type == "human" else "assistant", "content": str(msg.content)}
                    for msg in get_history(sid).messages
                    if not (msg.type == "system" and str(msg.content).startswith(config.memory_summary_tag))
                    and msg.type in {"human", "ai"}
                ],
            }
            for sid in list_session_ids()
        ]
    except Exception as exc:
        logger.exception("Could not load chat sessions")
        raise HTTPException(status_code=500, detail="无法读取会话列表") from exc


@app.patch("/sessions/{session_id}", dependencies=[Depends(require_token)])
async def rename_session(session_id: str, payload: RenameSessionRequest):
    _require_session(session_id)
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="标题不能为空")
    metadata = set_session_title(session_id, title, manual=True)
    return {"session_id": session_id, "title": metadata["title"]}


@app.delete("/sessions/{session_id}", dependencies=[Depends(require_token)])
async def remove_session(session_id: str):
    _require_session(session_id)
    delete_history(session_id)
    return {"session_id": session_id, "deleted": True}


@app.post("/sessions/{session_id}/pin", dependencies=[Depends(require_token)])
async def pin_session(session_id: str, payload: PinSessionRequest):
    _require_session(session_id)
    set_session_pinned(session_id, payload.pinned)
    return {"session_id": session_id, "pinned": payload.pinned}


@app.post("/chat", dependencies=[Depends(require_token), Depends(enforce_rate_limit)])
async def chat(payload: ChatRequest, request: Request):
    question = payload.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="question 不能为空")
    session_id = payload.session_id or f"chat_{uuid4().hex[:12]}"
    _validate_session_id(session_id)
    rag_service: RagService = request.app.state.rag_service

    chain_session_id = session_id
    replacement_index: int | None = None
    if payload.regenerate_message_index is not None:
        _require_session(session_id)
        original_messages = list(get_history(session_id).messages)
        visible_indexes = [
            index for index, message in enumerate(original_messages)
            if message.type in {"human", "ai"}
        ]
        visible_index = payload.regenerate_message_index
        if visible_index >= len(visible_indexes):
            raise HTTPException(status_code=409, detail="目标回答已不存在")
        replacement_index = visible_indexes[visible_index]
        target_answer = original_messages[replacement_index]
        if target_answer.type != "ai":
            raise HTTPException(status_code=409, detail="目标消息不是助手回答")
        previous_user_index = next(
            (index for index in reversed(visible_indexes[:visible_index])
             if original_messages[index].type == "human"),
            None,
        )
        if previous_user_index is None:
            raise HTTPException(status_code=409, detail="找不到对应的问题")
        previous_question = str(original_messages[previous_user_index].content).strip()
        if previous_question != question:
            raise HTTPException(status_code=409, detail="问题与目标回答不匹配")
        # 用一次性临时会话承载"目标问题之前"的历史前缀，跑完即删。
        chain_session_id = f"regen_{uuid4().hex}"
        save_history_messages(
            chain_session_id,
            original_messages[:previous_user_index],
            compress=False,
            touch=False,
        )

    async def event_stream():
        started = time.perf_counter()
        sources_sink: list = []
        metrics_sink: dict[str, Any] = {}
        generated_parts: list[str] = []
        aborted = False
        try:
            yield f"event: session\ndata: {json.dumps({'session_id': session_id}, ensure_ascii=False)}\n\n"
            # 链本身是 async 生成器，这里直接在同一事件循环上逐块转发，
            # 不再做 32 字切片，也不再需要工作线程与队列。
            async for chunk in rag_service.chain.astream(
                {
                    "input": question,
                    "sources_sink": sources_sink,
                    "metrics_sink": metrics_sink,
                },
                config.build_session_config(chain_session_id),
            ):
                text = str(chunk)
                if not text:
                    continue
                generated_parts.append(text)
                yield f"data: {json.dumps({'content': text}, ensure_ascii=False)}\n\n"

            if replacement_index is not None:
                replace_history_message(
                    session_id, replacement_index, "".join(generated_parts)
                )
            else:
                set_auto_session_title(session_id, question.replace("\n", " ")[:28])

            citation_payload = sources_sink[0] if sources_sink else {"cited": [], "references": []}
            yield f"event: sources\ndata: {json.dumps(citation_payload, ensure_ascii=False)}\n\n"

            metrics = {
                "session_id": session_id,
                "regenerate": replacement_index is not None,
                "question_chars": len(question),
                "answer_chars": sum(len(part) for part in generated_parts),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "aborted": aborted,
                **metrics_sink,
            }
            _trace(metrics)
            yield f"event: trace\ndata: {json.dumps(metrics, ensure_ascii=False)}\n\n"
            yield "event: done\ndata: [DONE]\n\n"
        except asyncio.CancelledError:
            # 客户端点"停止"：生成器被丢弃，本轮问答不会写入历史（与旧实现不同，见手册）。
            aborted = True
            _trace(
                {
                    "session_id": session_id,
                    "question_chars": len(question),
                    "answer_chars": sum(len(part) for part in generated_parts),
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    "aborted": True,
                    **metrics_sink,
                }
            )
            raise
        except Exception as exc:
            logger.exception("RAG stream failed")
            yield f"event: error\ndata: {json.dumps({'detail': '回答生成失败，请检查服务配置后重试'}, ensure_ascii=False)}\n\n"
        finally:
            if replacement_index is not None:
                delete_history(chain_session_id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/upload", dependencies=[Depends(require_token), Depends(enforce_rate_limit)])
async def upload(request: Request, file: UploadFile = File(...)):
    if Path(file.filename or "").suffix.lower() != ".txt":
        raise HTTPException(status_code=415, detail="目前仅支持 TXT 文件")
    try:
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=422, detail="文件内容不能为空")
        if len(raw) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="文件超过 20MB 上限")
        text = raw.decode("utf-8-sig")
        service: KnowledgeBaseService = request.app.state.knowledge_base_service
        result = await asyncio.to_thread(service.upload_by_str, text, Path(file.filename).name)
        return {"filename": Path(file.filename).name, "result": result}
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="文件必须使用 UTF-8 编码") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Knowledge base upload failed")
        raise HTTPException(status_code=500, detail="文件入库失败，请检查服务配置") from exc
