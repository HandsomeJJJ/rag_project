from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import math
import os
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _resolve_python_command(command: str) -> str:
    """把裸 `python`/`python3` 解析成当前进程解释器。

    原因：mcp_servers.json 里写的是 "python"，它取决于 PATH。若启动 FastAPI 时
    没有激活 backend/.venv，子进程会 import 不到 mcp，MCP 会静默降级成不可用。
    """
    if os.getenv("MCP_RESOLVE_PYTHON", "1") == "0":
        return command
    if command not in {"python", "python3", "py"}:
        return command
    return sys.executable or command


# MCP服务器配置
@dataclass(frozen=True)
class MCPServerSpec:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    transport: str = "stdio"

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> MCPServerSpec | None:
        name = str(raw.get("name") or raw.get("server_name") or raw.get("id") or "").strip()
        raw_command = str(raw.get("command") or raw.get("exec") or "").strip()
        command = _resolve_python_command(raw_command)
        if not name or not command:
            return None

        args = raw.get("args") or []
        if isinstance(args, str):
            args = [args]

        env = raw.get("env") or {}
        if not isinstance(env, dict):
            env = {}
        if command != raw_command:
            # 让子进程内部的嵌套 python 调用也落在同一个解释器上。
            bin_dir = os.path.dirname(command)
            env = {
                **env,
                "PATH": bin_dir + os.pathsep + env.get("PATH", os.environ.get("PATH", "")),
                "VIRTUAL_ENV": os.environ.get("VIRTUAL_ENV", os.path.dirname(bin_dir)),
            }

        cwd = raw.get("cwd") or None
        transport = str(raw.get("transport") or "stdio").strip().lower()
        if cwd:
            cwd_path = Path(str(cwd)).expanduser()
            if not cwd_path.is_absolute():
                project_root = Path(__file__).resolve().parents[2]
                cwd_path = project_root / cwd_path
            cwd = str(cwd_path)

        return cls(
            name=name,
            command=command,
            args=tuple(str(arg) for arg in args),
            env={str(key): str(value) for key, value in env.items()},
            cwd=str(cwd) if cwd else None,
            transport=transport,
        )


@dataclass(frozen=True)
class MCPToolInfo:
    server_name: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)

    @property
    def qualified_name(self) -> str:
        return f"{self.server_name}.{self.name}"


def _load_json_from_path(path_text: str) -> Any:
    path = Path(path_text).expanduser()
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _default_config_candidates() -> list[Path]:
    backend_dir = Path(__file__).resolve().parents[1]
    project_root = backend_dir.parent
    return [
        project_root / "mcp_servers.json",
        backend_dir / "config" / "mcp_servers.json",
    ]


def _load_server_spec_items() -> list[dict[str, Any]]:
    config_path = os.getenv("MCP_SERVER_CONFIG_PATH", "").strip()
    config_json = os.getenv("MCP_SERVERS_JSON", "").strip()

    raw: Any = None
    if config_path:
        configured_path = Path(config_path).expanduser()
        if not configured_path.is_absolute():
            project_root = Path(__file__).resolve().parents[2]
            project_relative = project_root / configured_path
            configured_path = project_relative if project_relative.exists() else configured_path
        try:
            raw = _load_json_from_path(str(configured_path))
        except (OSError, json.JSONDecodeError):
            return []
    elif config_json:
        try:
            raw = json.loads(config_json)
        except json.JSONDecodeError:
            try:
                raw = _load_json_from_path(config_json)
            except (OSError, json.JSONDecodeError):
                return []
    else:
        for candidate in _default_config_candidates():
            if not candidate.exists():
                continue
            try:
                raw = _load_json_from_path(str(candidate))
                break
            except (OSError, json.JSONDecodeError):
                continue

    if raw is None:
        return []
    if isinstance(raw, dict) and isinstance(raw.get("servers"), list):
        return [item for item in raw["servers"] if isinstance(item, dict)]
    if isinstance(raw, dict) and ("name" in raw or "command" in raw):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _require_mcp_sdk():
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError as exc:  # pragma: no cover - runtime dependency guard
        raise RuntimeError(
            "MCP SDK is not installed. Add `mcp` to requirements and install dependencies first."
        ) from exc

    return ClientSession, StdioServerParameters, stdio_client


def _tool_schema_text(schema: dict[str, Any]) -> str:
    if not schema:
        return "{}"
    try:
        return json.dumps(schema, ensure_ascii=False, indent=2)
    except TypeError:
        return str(schema)


def _stringify_tool_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, list):
        parts = [_stringify_tool_content(item) for item in content]
        return "\n".join(part for part in parts if part)
    text = getattr(content, "text", None)
    if text is not None:
        return str(text)
    data = getattr(content, "model_dump", None)
    if callable(data):
        try:
            return json.dumps(data(), ensure_ascii=False)
        except TypeError:
            pass
    return str(content)


def _parse_tools(result: Any, server_name: str) -> list[MCPToolInfo]:
    tools: list[MCPToolInfo] = []
    for tool in getattr(result, "tools", []) or []:
        input_schema = (
            getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None) or {}
        )
        tools.append(
            MCPToolInfo(
                server_name=server_name,
                name=str(getattr(tool, "name", "")).strip(),
                description=str(getattr(tool, "description", "") or "").strip(),
                input_schema=dict(input_schema) if isinstance(input_schema, dict) else {},
            )
        )
    return tools


@asynccontextmanager
async def _open_session(spec: MCPServerSpec):
    """stdio 和 ClientSession 必须在同一任务内进入并退出 AnyIO 上下文。"""
    if spec.transport != "stdio":
        raise NotImplementedError("仅支持 stdio 类型的 MCP 服务")
    ClientSession, StdioServerParameters, stdio_client = _require_mcp_sdk()
    params = StdioServerParameters(
        command=spec.command,
        args=list(spec.args),
        env=spec.env or None,
        cwd=spec.cwd,
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


def _tool_result(result: Any) -> str:
    if getattr(result, "isError", False):
        # 第三方工具的异常可能包含完整输入、凭证或内部地址。
        return "MCP 工具未成功执行，请勿将本次结果作为依据。"
    return _stringify_tool_content(getattr(result, "content", result)) or "工具未返回内容。"


def describe_tools(tools: list[MCPToolInfo]) -> str:
    if not tools:
        return "当前没有配置可用的外部 MCP 工具。"
    lines = ["可用的外部 MCP 工具："]
    for tool in tools:
        lines.append(
            f"- {tool.qualified_name}: {tool.description or '无描述'}\n"
            f"  入参: {_tool_schema_text(tool.input_schema)}"
        )
    return "\n".join(lines)


class MCPServerConnection:
    """单个 owner 任务负责从握手直到关闭的整个生命周期。"""

    def __init__(self, spec: MCPServerSpec, call_timeout: float = 30.0):
        self.spec = spec
        self.call_timeout = call_timeout
        self.session = None
        self._owner: asyncio.Task | None = None
        self._closing = asyncio.Event()
        self._lock = asyncio.Lock()
        self._tools: list[MCPToolInfo] = []

    @property
    def healthy(self) -> bool:
        return self.session is not None and not self._closing.is_set()

    @property
    def tools(self) -> list[MCPToolInfo]:
        return list(self._tools)

    async def _serve(self, ready: asyncio.Future) -> None:
        try:
            async with _open_session(self.spec) as session:
                self._tools = _parse_tools(await session.list_tools(), self.spec.name)
                if ready.done():
                    return
                self.session = session
                ready.set_result(self.tools)
                await self._closing.wait()
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                logger.warning("MCP 连接关闭异常 (%s)", type(exc).__name__)
        finally:
            self.session = None
            self._tools = []
            if not ready.done():
                ready.set_exception(ConnectionError("MCP 握手中断"))

    async def start(self, *, refresh: bool = False) -> list[MCPToolInfo]:
        async with self._lock:
            if self.healthy and not refresh:
                return self.tools
            await self._close_owner()
            self._closing = asyncio.Event()
            ready = asyncio.get_running_loop().create_future()
            self._owner = asyncio.create_task(
                self._serve(ready), name=f"mcp-owner-{self.spec.name}"
            )
            try:
                return await asyncio.wait_for(ready, self.call_timeout)
            except BaseException:
                self._owner.cancel()
                await asyncio.gather(self._owner, return_exceptions=True)
                self._owner = None
                raise

    async def _close_owner(self) -> None:
        if self._owner is not None:
            self._closing.set()
            await self._owner
            self._owner = None

    async def stop(self) -> None:
        async with self._lock:
            await self._close_owner()

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> str:
        if not self.healthy:
            await self.start()
        session = self.session
        if session is None:
            raise ConnectionError("MCP 未连接")
        try:
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments or {}), self.call_timeout
            )
            return _tool_result(result)
        except asyncio.TimeoutError:
            # 上游可能已执行成功，不自动重放有副作用的调用。
            raise
        except Exception:
            async with self._lock:
                if self.session is session:
                    await self._close_owner()
            raise


class MCPConnectionPool:
    """在专属事件循环上复用连接，外部请求只提交协程。"""

    def __init__(self, servers: list[MCPServerSpec], call_timeout: float = 30.0):
        self.connections = {s.name: MCPServerConnection(s, call_timeout) for s in servers}
        self.call_timeout = call_timeout
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop, name="mcp-connection-pool", daemon=True
        )
        self._dead = False

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    def submit(self, coro) -> concurrent.futures.Future:
        if self._dead or not self._thread.is_alive():
            coro.close()
            raise RuntimeError("MCP 连接池已关闭")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _wait(self, coro, timeout: float):
        pending = self.submit(coro)
        try:
            return pending.result(timeout)
        except concurrent.futures.TimeoutError:
            pending.cancel()
            raise

    def start(self) -> list[MCPToolInfo]:
        self._thread.start()
        if not self._ready.wait(self.call_timeout):
            raise RuntimeError("MCP 事件循环线程未启动")
        return self.list_tools_sync()

    async def _list_all(self, refresh: bool) -> list[MCPToolInfo]:
        async def load(conn: MCPServerConnection) -> list[MCPToolInfo]:
            try:
                return await conn.start(refresh=refresh)
            except Exception as exc:
                logger.warning("MCP 服务不可用 (%s)", type(exc).__name__)
                return []

        groups = await asyncio.gather(*(load(conn) for conn in self.connections.values()))
        return [tool for group in groups for tool in group]

    async def alist_tools(self, refresh: bool = False) -> list[MCPToolInfo]:
        return await asyncio.wrap_future(self.submit(self._list_all(refresh)))

    def list_tools_sync(self, refresh: bool = False) -> list[MCPToolInfo]:
        # 额外给子进程退出及跨线程调度留少量时间。
        return self._wait(self._list_all(refresh), self.call_timeout + 5)

    async def acall_tool(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> str:
        conn = self.connections[server_name]
        return await asyncio.wrap_future(self.submit(conn.call_tool(tool_name, arguments)))

    def call_tool_sync(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        conn = self.connections[server_name]
        return self._wait(conn.call_tool(tool_name, arguments), 2 * self.call_timeout + 5)

    async def _stop_all(self) -> None:
        await asyncio.gather(*(c.stop() for c in self.connections.values()))

    def shutdown(self, timeout: float = 20.0) -> None:
        if self._dead:
            return
        try:
            self._wait(self._stop_all(), timeout)
        except Exception as exc:
            logger.warning("MCP 连接池未能正常关闭 (%s)", type(exc).__name__)
        finally:
            self._dead = True
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout)

    def live_servers(self) -> list[str]:
        return [name for name, conn in self.connections.items() if conn.healthy]


def _run_sync(async_fn, *args):
    """兼容从事件循环内调用的旧同步入口。异步业务路径直接 await。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(async_fn(*args))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(lambda: asyncio.run(async_fn(*args))).result()


class MCPClientManager:
    def __init__(self, servers: list[MCPServerSpec] | None = None, persistent: bool = True):
        self.servers = servers or []
        self._tool_cache: list[MCPToolInfo] | None = None
        self._persistent_enabled = persistent and bool(self.servers)
        self._pool: MCPConnectionPool | None = None

    @classmethod
    def from_environment(cls, persistent: bool = True) -> MCPClientManager:
        specs = []
        for item in _load_server_spec_items():
            spec = MCPServerSpec.from_mapping(item)
            if spec is not None:
                specs.append(spec)
        return cls(specs, persistent=persistent)

    def has_servers(self) -> bool:
        return bool(self.servers)

    def start(self) -> bool:
        if not self._persistent_enabled or self._pool is not None:
            return bool(self._pool)
        pool = MCPConnectionPool(self.servers, call_timeout=self._timeout())
        try:
            tools = pool.start()
            if pool.live_servers():
                self._pool = pool
                self._tool_cache = tools
                return True
        except Exception as exc:
            logger.warning("MCP 常驻连接不可用 (%s)", type(exc).__name__)
        pool.shutdown()
        return False

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown()
            self._pool = None
        self._tool_cache = None

    def has_live_servers(self) -> bool:
        return bool(self.live_server_names())

    def live_server_names(self) -> list[str]:
        return self._pool.live_servers() if self._pool else []

    def _timeout(self) -> float:
        try:
            seconds = float(os.getenv("MCP_CALL_TIMEOUT", "30"))
            if math.isfinite(seconds) and seconds > 0:
                return seconds
        except ValueError:
            pass
        return 30.0

    async def list_tools(self, refresh: bool = False) -> list[MCPToolInfo]:
        if not self.servers:
            return []
        if self._pool is not None:
            try:
                self._tool_cache = await self._pool.alist_tools(refresh=refresh)
                return list(self._tool_cache)
            except Exception as exc:
                logger.warning("MCP 工具发现改用临时会话 (%s)", type(exc).__name__)
        if self._tool_cache is not None and not refresh:
            return list(self._tool_cache)
        return await self._list_tools_ephemeral()

    async def _list_tools_ephemeral(self) -> list[MCPToolInfo]:
        async def discover(server: MCPServerSpec) -> list[MCPToolInfo]:
            async with _open_session(server) as session:
                return _parse_tools(await session.list_tools(), server.name)

        async def load(server: MCPServerSpec) -> list[MCPToolInfo]:
            try:
                return await asyncio.wait_for(discover(server), self._timeout())
            except Exception as exc:
                logger.warning("MCP 临时会话未能加载工具 (%s)", type(exc).__name__)
                return []

        groups = await asyncio.gather(*(load(server) for server in self.servers))
        tools = [tool for group in groups for tool in group]
        self._tool_cache = tools or None
        return tools

    def list_tools_sync(self, refresh: bool = False) -> list[MCPToolInfo]:
        if self._pool is not None:
            return self._pool.list_tools_sync(refresh=refresh)
        if self._tool_cache is not None and not refresh:
            return list(self._tool_cache)
        if not self.servers:
            return []
        return _run_sync(self.list_tools, refresh)

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        if self._pool is not None:
            return await self._pool.acall_tool(server_name, tool_name, arguments)

        server = {s.name: s for s in self.servers}[server_name]

        async def invoke() -> str:
            async with _open_session(server) as session:
                return _tool_result(await session.call_tool(tool_name, arguments or {}))

        return await asyncio.wait_for(invoke(), self._timeout())

    def call_tool_sync(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        if self._pool is not None:
            return self._pool.call_tool_sync(server_name, tool_name, arguments)
        return _run_sync(self.call_tool, server_name, tool_name, arguments)

    def describe_tools_text(self, refresh: bool = False) -> str:
        return describe_tools(self.list_tools_sync(refresh=refresh))

    async def adescribe_tools_text(self, refresh: bool = False) -> str:
        return describe_tools(await self.list_tools(refresh=refresh))
