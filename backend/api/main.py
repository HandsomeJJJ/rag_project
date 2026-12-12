from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from api.library import Library
from core import config
from core.access import authenticate, read_upload
from generation.rag_service import RagService
from ingestion.ingest_service import KnowledgeBaseService
from memory import history_store as store

logger = logging.getLogger("uvicorn.error.rag")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create expensive RAG and ingestion services once per application process."""
    authenticate()  # 启动时校验令牌配置
    rag = await asyncio.to_thread(RagService)
    try:
        app.state.rag_service = rag
        app.state.knowledge_base_service = await asyncio.to_thread(KnowledgeBaseService)
        yield
    finally:
        await asyncio.to_thread(rag.shutdown)


class UploadLimit:
    """限制整个 multipart 请求，包括没有 Content-Length 的分段传输。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/upload" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        headers = Request(scope).headers
        remaining = config.upload_max_bytes + 1024 * 1024
        size = headers.get("content-length")
        if size is not None and (not size.isdecimal() or len(size) > 16 or int(size) > remaining):
            return await JSONResponse({"detail": "上传请求过大"}, status_code=413)(
                scope, receive, send
            )

        async def bounded_receive():
            nonlocal remaining
            item = await receive()
            remaining -= len(item.get("body", b""))
            if remaining < 0:
                raise HTTPException(413, "上传请求过大")
            return item

        return await self.app(scope, bounded_receive, send)


app = FastAPI(title="Legal RAG API", version="2.0.0", lifespan=lifespan)
app.add_middleware(UploadLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Can-Upload"],
)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=20000)
    session_id: str | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    regenerate_message_id: str | None = Field(default=None, min_length=1, max_length=128)
    regenerate_message_index: int | None = Field(default=None, ge=0)


class FeedbackRequest(BaseModel):
    rating: Literal["up", "down"] | None
    note: str = Field("", max_length=500)
    expected_revision: int | None = Field(None, ge=0)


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
        self._prune_at = 0.0

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if now >= self._prune_at:
                # 完全恢复的桶与新桶等价，避免长期保存不活跃来源。
                expire = now - self.capacity / self.rate
                self._buckets = {k: v for k, v in self._buckets.items() if v[1] > expire}
                self._prune_at = now + 60
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1, now)
            return True


_rate_limiter = TokenBucket(config.rate_limit_rps, config.rate_limit_burst)


async def require_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header and not header.startswith("Bearer "):
        raise HTTPException(401, "请使用 Bearer 令牌")
    token = header.removeprefix("Bearer ") if header else request.headers.get("x-api-key", "")
    owner = authenticate(token)
    if owner is None:
        raise HTTPException(status_code=401, detail="缺少或错误的访问令牌")
    return owner


def enforce_rate_limit(request: Request, owner: str = Depends(require_token)) -> None:
    if not config.rate_limit_enabled:
        return
    key = owner if owner != "local" else (request.client.host if request.client else "anonymous")
    if not _rate_limiter.allow(key):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


def _validate_session_id(sid):
    try:
        store.validate_id(sid)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _require(result):
    if not result:
        raise HTTPException(404, "会话不存在")
    return result


def _trace(metrics: dict[str, Any]) -> None:
    if not bool(getattr(config, "request_trace_enabled", True)):
        return
    logger.info("RAG_TRACE %s", json.dumps(metrics, ensure_ascii=False))


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _library(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    service = request.app.state.rag_service
    snapshot = service.hybrid_retriever.snapshot()
    current = getattr(service, "_library", None)
    if current is None or current.key != snapshot.key:
        current = Library(snapshot)
        service._library = current
    return current


@app.get("/library", dependencies=[Depends(require_token)])
def library(request: Request, response: Response):
    return {"laws": _library(request, response).laws}


@app.get("/library/articles", dependencies=[Depends(require_token)])
def library_articles(
    request: Request,
    response: Response,
    source: str = Query("", max_length=256),
    version: str = Query("", max_length=128),
    q: str = Query("", max_length=100),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
):
    return _library(request, response).search(source, version, q, offset, limit)


@app.post(
    "/sessions/{session_id}/messages/{message_id}/feedback",
    dependencies=[Depends(enforce_rate_limit)],
)
def feedback(
    session_id: str, message_id: str, payload: FeedbackRequest, owner: str = Depends(require_token)
):
    _validate_session_id(session_id)
    value = {"rating": payload.rating, "note": payload.note.strip()} if payload.rating else None
    try:
        if not store.set_feedback(
            session_id, message_id, value, owner=owner, revision=payload.expected_revision
        ):
            raise HTTPException(404, "回答不存在")
    except store.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"feedback": value}


@app.get("/sessions")
def sessions(
    response: Response,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    q: str = Query("", max_length=80),
    owner: str = Depends(require_token),
):
    response.headers["X-Can-Upload"] = "1" if owner == "local" else "0"
    response.headers["Cache-Control"] = "no-store"
    return store.list_sessions(owner=owner, limit=limit, offset=offset, q=q)


@app.get("/sessions/{session_id}")
def session_detail(session_id: str, response: Response, owner: str = Depends(require_token)):
    _validate_session_id(session_id)
    response.headers["Cache-Control"] = "no-store"
    return _require(store.get_session(session_id, owner=owner))


@app.patch("/sessions/{session_id}")
def rename_session(
    session_id: str, payload: RenameSessionRequest, owner: str = Depends(require_token)
):
    _validate_session_id(session_id)
    title = payload.title.strip()
    if not title:
        raise HTTPException(422, "标题不能为空")
    _require(store.update_session(session_id, title=title, owner=owner))
    return {"session_id": session_id, "title": title}


@app.delete("/sessions/{session_id}")
def remove_session(session_id: str, owner: str = Depends(require_token)):
    _validate_session_id(session_id)
    _require(store.delete_history(session_id, owner=owner))
    return {"session_id": session_id, "deleted": True}


@app.post("/sessions/{session_id}/pin")
def pin_session(session_id: str, payload: PinSessionRequest, owner: str = Depends(require_token)):
    _validate_session_id(session_id)
    _require(store.update_session(session_id, pinned=payload.pinned, owner=owner))
    return {"session_id": session_id, "pinned": payload.pinned}


def _prepare(payload, sid, question, owner):
    index = payload.regenerate_message_index
    mid = payload.regenerate_message_id
    if index is not None and mid:
        raise HTTPException(422, "请只指定一个目标回答")
    replace = index is not None or bool(mid)
    session = store.get_session(sid, owner=owner, detail=replace)
    if replace or (payload.session_id and payload.expected_revision):
        _require(session)
    revision = session["revision"] if session else 0
    if payload.expected_revision not in (None, revision):
        raise HTTPException(409, "会话已变化，请刷新后重试")
    if replace:
        messages = session["messages"]
        if index is None:
            index = next((i for i, m in enumerate(messages) if m["id"] == mid), -1)
        if (
            index < 1
            or index >= len(messages)
            or messages[index]["role"] != "assistant"
            or messages[index - 1]["role"] != "user"
            or messages[index - 1]["content"].strip() != question
        ):
            raise HTTPException(409, "问题与目标回答不匹配，请刷新会话")
        mid = messages[index]["id"]
    return revision, mid


def _event(kind, payload):
    prefix = f"event: {kind}\n" if kind else ""
    return prefix + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


@app.post("/chat", dependencies=[Depends(enforce_rate_limit)])
async def chat(payload: ChatRequest, request: Request, owner: str = Depends(require_token)):
    question = payload.question.strip()
    if not question:
        raise HTTPException(422, "question 不能为空")
    sid = payload.session_id or f"chat_{uuid4().hex[:12]}"
    _validate_session_id(sid)
    revision, mid = await asyncio.to_thread(_prepare, payload, sid, question, owner)
    service = request.app.state.rag_service

    async def event_stream():
        started = time.perf_counter()
        citations, parts, stats = [], [], {}
        metrics = {
            "request_id": uuid4().hex,
            "session_id": sid,
            "regenerate": bool(mid),
            "question_chars": len(question),
            "aborted": False,
        }
        try:
            yield _event("session", {"session_id": sid})
            history, current = await asyncio.to_thread(
                store.load_context, sid, owner=owner, replace_id=mid, question=question
            )
            if current != revision:
                raise store.Conflict("会话已变化，请刷新后重试")
            stream = service._run_agent_stream(question, history, citations, stats)
            async with aclosing(stream):
                async for chunk in stream:
                    if not chunk:
                        continue
                    if not parts:
                        metrics["first_token_ms"] = round((time.perf_counter() - started) * 1000, 1)
                    parts.append(str(chunk))
                    yield _event("", {"content": str(chunk)})
            answer = "".join(parts)
            if not answer.strip():
                yield _event("error", {"detail": "没有收到有效回答，原记录已保留"})
                return
            if await request.is_disconnected():
                metrics["aborted"] = True
                return
            sources = citations[0] if citations else {"cited": [], "references": []}
            message_id, new_revision = await asyncio.to_thread(
                store.commit_turn,
                sid,
                question,
                answer,
                sources,
                owner=owner,
                expected_revision=revision,
                replace_id=mid,
            )
            metrics.update(
                {
                    key: value
                    for key, value in stats.items()
                    if key not in {"question", "search_query", "answer"}
                }
            )
            metrics.update(
                message_id=message_id,
                revision=new_revision,
                answer_chars=len(answer),
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
            )
            yield _event("sources", sources)
            yield _event("trace", metrics)
            yield "event: done\ndata: [DONE]\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            metrics["aborted"] = True
            raise
        except store.Conflict as exc:
            yield _event("error", {"status": 409, "detail": str(exc)})
        except Exception as exc:
            logger.error(
                "生成或保存失败 request_id=%s type=%s",
                metrics["request_id"],
                type(exc).__name__,
            )
            yield _event("error", {"detail": "生成或保存失败，请刷新会话后重试"})
        finally:
            metrics.setdefault("latency_ms", round((time.perf_counter() - started) * 1000, 1))
            metrics["committed"] = "revision" in metrics
            _trace(metrics)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/upload", dependencies=[Depends(enforce_rate_limit)])
async def upload(
    request: Request, file: UploadFile = File(...), owner: str = Depends(require_token)
):
    if owner != "local":
        raise HTTPException(403, "仅管理员可更新共享知识库")
    filename = Path(file.filename or "").name
    if Path(filename).suffix.lower() != ".txt":
        raise HTTPException(415, "目前仅支持 TXT 文件")
    if file.size is not None and file.size > config.upload_max_bytes:
        raise HTTPException(413, "文件超过 20 MB 上限")
    raw = await file.read(config.upload_max_bytes + 1)
    if len(raw) > config.upload_max_bytes:
        raise HTTPException(413, "文件超过 20 MB 上限")
    try:
        text = await asyncio.to_thread(read_upload, filename, raw)
    except ValueError as exc:
        raise HTTPException(422 if not raw.strip() else 400, str(exc)) from exc
    try:
        result = await asyncio.to_thread(
            request.app.state.knowledge_base_service.upload_by_str, text, filename
        )
        return {"filename": filename, "result": result}
    except Exception as exc:
        logger.error("入库失败 type=%s", type(exc).__name__)
        raise HTTPException(500, "文件入库失败，请检查服务配置") from exc
