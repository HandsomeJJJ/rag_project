from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import sys
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

def _resolve_python_command(command: str) -> str:
    """把裸 `python`/`python3` 解析成当前进程解释器。

    原因：mcp_servers.json 里写的是 "python"，它取决于 PATH。若启动 FastAPI 时
    没有激活 backend/.venv，子进程会 import 不到 mcp，MCP 会静默降级成不可用。
    """
    if os.getenv("MCP_RESOLVE_PYTHON", "1") == "0":
        return command
    if os.path.basename(command) not in {"python", "python3", "py"}:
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
    def from_mapping(cls, raw: dict[str, Any]) -> "MCPServerSpec | None":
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
                "VIRTUAL_ENV": os.environ.get("VIRTUAL_ENV", os.path.dirname(os.path.dirname(bin_dir))),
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
            getattr(tool, "inputSchema", None)
            or getattr(tool, "input_schema", None)
            or {}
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


class MCPServerConnection:
    """一条长驻的 stdio MCP 会话：子进程与 initialize 握手只发生一次。"""

    def __init__(self, spec: MCPServerSpec, call_timeout: float = 30.0):
        self.spec = spec
        self.call_timeout = call_timeout
        self.session = None
        self._stack: AsyncExitStack | None = None
        self._tools: list[MCPToolInfo] = []
        self._lock = asyncio.Lock()
        self.healthy = False

    async def start(self) -> list[MCPToolInfo]:
        ClientSession, StdioServerParameters, stdio_client = _require_mcp_sdk()
        await self.stop()

        params = StdioServerParameters(
            command=self.spec.command,
            args=list(self.spec.args),
            env=self.spec.env or None,
            cwd=self.spec.cwd,
        )
        stack = AsyncExitStack()
        try:
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            tools = _parse_tools(await session.list_tools(), self.spec.name)
        except BaseException:
            await stack.aclose()
            self.session = None
            self.healthy = False
            raise

        self._stack = stack
        self.session = session
        self._tools = tools
        self.healthy = True
        return list(tools)

    async def stop(self) -> None:
        stack, self.session, self.healthy = self._stack, None, False
        self._stack = None
        if stack is not None:
            # 逆序退出：先关 ClientSession，再让 stdio_client 终止子进程。
            try:
                await stack.aclose()
            except Exception:
                pass

    async def restart(self) -> list[MCPToolInfo]:
        return await self.start()

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> str:
        if self.session is None:
            raise RuntimeError(f"MCP server 未启动: {self.spec.name}")
        result = await asyncio.wait_for(
            self.session.call_tool(tool_name, arguments or {}), self.call_timeout
        )
        text = _stringify_tool_content(getattr(result, "content", result))
        if not text:
            dump = getattr(result, "model_dump", None)
            text = json.dumps(
                {
                    "server": self.spec.name,
                    "tool": tool_name,
                    "result": dump() if callable(dump) else str(result),
                },
                ensure_ascii=False,
                default=str,
            )
        return text

    @property
    def tools(self) -> list[MCPToolInfo]:
        return list(self._tools)


class MCPConnectionPool:
    """在专用事件循环线程上持有一组长驻连接，供同步与异步调用方共用。

    单独起线程的原因：ClientSession 与创建它的 loop 绑定，而调用方可能来自
    FastAPI 的 loop、Streamlit 的主线程，或 asyncio.to_thread 的工作线程。
    """

    def __init__(self, servers: list[MCPServerSpec], call_timeout: float = 30.0):
        self.connections = {s.name: MCPServerConnection(s, call_timeout) for s in servers}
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
            pending = [t for t in asyncio.all_tasks(self._loop) if not t.done()]
            for task in pending:
                task.cancel()
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()

    def start(self, timeout: float = 60.0) -> dict[str, list[MCPToolInfo]]:
        self._thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("MCP 事件循环线程未启动")
        return self.submit(self._astart_all(), timeout=timeout).result(timeout)

    async def _astart_all(self) -> dict[str, list[MCPToolInfo]]:
        started: dict[str, list[MCPToolInfo]] = {}
        for name, conn in self.connections.items():
            try:
                started[name] = await conn.start()
            except Exception as exc:
                print(f"[MCP] server {name} 启动失败: {exc}")
                started[name] = []
                conn.healthy = False
        return started

    def submit(self, coro, timeout: float | None = None) -> concurrent.futures.Future:
        if self._dead or not self._thread.is_alive():
            raise RuntimeError("MCP 连接池已关闭")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def _await_from_any_loop(self, coro) -> Any:
        # 把连接池 loop 上的协程转成"调用方所在 loop 可 await"的对象。
        return await asyncio.wrap_future(self.submit(coro))

    async def acall_tool(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> str:
        conn = self.connections.get(server_name)
        if conn is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        return await self._await_from_any_loop(self._guarded_call(conn, tool_name, arguments))

    async def _guarded_call(
        self, conn: MCPServerConnection, tool_name: str, arguments: dict[str, Any] | None
    ) -> str:
        if not conn.healthy:
            await conn.restart()
        try:
            return await conn.call_tool(tool_name, arguments)
        except Exception:
            # 会话可能在 server 崩溃后失效：重连一次再试，仍失败则交回上层降级。
            await conn.restart()
            return await conn.call_tool(tool_name, arguments)

    async def alist_tools(self, refresh: bool = False) -> list[MCPToolInfo]:
        return await self._await_from_any_loop(self._alisten_all(refresh))

    async def _alisten_all(self, refresh: bool) -> list[MCPToolInfo]:
        tools: list[MCPToolInfo] = []
        for conn in self.connections.values():
            if refresh or not conn.tools:
                try:
                    await conn.restart()
                except Exception:
                    continue
            tools.extend(conn.tools)
        return tools

    def call_tool_sync(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> str:
        conn = self.connections.get(server_name)
        if conn is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        return self.submit(self._guarded_call(conn, tool_name, arguments)).result(
            timeout or self.connections[server_name].call_timeout + 30.0
        )

    def list_tools_sync(self, refresh: bool = False, timeout: float = 60.0) -> list[MCPToolInfo]:
        return self.submit(self._alisten_all(refresh)).result(timeout)

    def shutdown(self, timeout: float = 20.0) -> None:
        if self._dead:
            return
        try:
            # 必须在置 _dead 之前提交，否则 submit 会拒绝并让协程从未被 await。
            self.submit(self._astop_all()).result(timeout)
        except Exception:
            pass
        finally:
            self._dead = True
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout)

    async def _astop_all(self) -> None:
        for conn in self.connections.values():
            await conn.stop()

    def live_servers(self) -> list[str]:
        return [name for name, conn in self.connections.items() if conn.healthy]


# MCP客户端管理器
class MCPClientManager:
    def __init__(self, servers: list[MCPServerSpec] | None = None, persistent: bool = True):
        self.servers = servers or []
        self._tool_cache: list[MCPToolInfo] | None = None
        self._persistent_enabled = persistent and bool(self.servers)
        self._pool: MCPConnectionPool | None = None

    @classmethod
    def from_environment(cls, persistent: bool = True) -> "MCPClientManager":
        specs = []
        for item in _load_server_spec_items():
            spec = MCPServerSpec.from_mapping(item)
            if spec is not None:
                specs.append(spec)
        return cls(specs, persistent=persistent)

    def has_servers(self) -> bool:
        return bool(self.servers)

    def start(self) -> bool:
        """建立长驻连接；失败则退回"每次调用新建会话"的旧路径，保证功能不中断。"""
        if not self._persistent_enabled or self._pool is not None:
            return bool(self._pool)
        pool = None
        try:
            pool = MCPConnectionPool(self.servers)
            pool.start()
        except Exception as exc:
            print(f"[MCP] 长驻连接不可用，退回按调用新建会话: {exc}")
            if pool is not None:
                pool.shutdown()
            return False

        if not pool.live_servers():
            pool.shutdown()
            print("[MCP] 所有 MCP server 均未建立可用长驻连接，退回临时会话模式")
            return False

        self._pool = pool
        return True

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown()
            self._pool = None

    def has_live_servers(self) -> bool:
        return bool(self._pool and self._pool.live_servers())

    def live_server_names(self) -> list[str]:
        return self._pool.live_servers() if self._pool else []

    def _server_map(self) -> dict[str, MCPServerSpec]:
        return {server.name: server for server in self.servers}

    def _timeout(self) -> float:
        try:
            return float(os.getenv("MCP_CALL_TIMEOUT", "30"))
        except ValueError:
            return 30.0

    async def list_tools(self, refresh: bool = False) -> list[MCPToolInfo]:
        if self._pool is not None:
            try:
                tools = await self._pool.alist_tools(refresh=refresh)
                self._tool_cache = tools
                return list(tools)
            except Exception as exc:
                print(f"[MCP] 长驻会话列举工具失败，改用临时会话: {exc}")
        if self._tool_cache is not None and not refresh:
            return list(self._tool_cache)
        if not self.servers:
            self._tool_cache = []
            return []
        return list(await self._list_tools_ephemeral())

    async def _list_tools_ephemeral(self) -> list[MCPToolInfo]:
        ClientSession, StdioServerParameters, stdio_client = _require_mcp_sdk()
        tools: list[MCPToolInfo] = []
        for server in self.servers:
            if server.transport != "stdio":
                continue
            params = StdioServerParameters(
                command=server.command,
                args=list(server.args),
                env=server.env or None,
                cwd=server.cwd,
            )
            try:
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools.extend(_parse_tools(await session.list_tools(), server.name))
            except Exception as exc:
                print(f"[MCP] server {server.name} 连接失败: {exc}")
        self._tool_cache = tools
        return list(tools)

    def list_tools_sync(self, refresh: bool = False) -> list[MCPToolInfo]:
        if self._pool is not None:
            try:
                return self._pool.list_tools_sync(refresh=refresh)
            except Exception as exc:
                print(f"[MCP] 长驻连接列举失败，改用临时会话: {exc}")
        return asyncio.run(self.list_tools(refresh=refresh))

    async def call_tool(self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None) -> str:
        if self._pool is not None:
            if server_name not in self._pool.connections:
                raise KeyError(f"Unknown MCP server: {server_name}")
            return await self._pool.acall_tool(server_name, tool_name, arguments)

        servers = self._server_map()
        if server_name not in servers:
            raise KeyError(f"Unknown MCP server: {server_name}")

        server = servers[server_name]
        if server.transport != "stdio":
            raise NotImplementedError(f"Unsupported MCP transport: {server.transport}")

        ClientSession, StdioServerParameters, stdio_client = _require_mcp_sdk()
        params = StdioServerParameters(
            command=server.command,
            args=list(server.args),
            env=server.env or None,
            cwd=server.cwd,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await asyncio.wait_for(
                    session.call_tool(tool_name, arguments or {}), self._timeout()
                )
                text = _stringify_tool_content(getattr(result, "content", result))
                if not text:
                    text = json.dumps(
                        {
                            "server": server_name,
                            "tool": tool_name,
                            "result": getattr(result, "model_dump", lambda: str(result))(),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                return text

    def call_tool_sync(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> str:
        if self._pool is not None:
            return self._pool.call_tool_sync(
                server_name, tool_name, arguments, timeout=self._timeout() + 30.0
            )
        return asyncio.run(self.call_tool(server_name, tool_name, arguments))

    def describe_tools_text(self, refresh: bool = False) -> str:
        try:
            tools = self.list_tools_sync(refresh=refresh)
        except Exception as exc:
            return f"当前无法加载外部 MCP 工具: {exc}"
        if not tools:
            return "当前没有配置可用的外部 MCP 工具。"

        lines = ["可用的外部 MCP 工具："]
        for tool in tools:
            lines.append(
                f"- {tool.qualified_name}: {tool.description or '无描述'}\n"
                f"  入参: {_tool_schema_text(tool.input_schema)}"
            )
        return "\n".join(lines)
