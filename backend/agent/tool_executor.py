from __future__ import annotations

import logging
import re
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import Field, create_model

from agent.mcp_client import MCPClientManager, MCPToolInfo

logger = logging.getLogger(__name__)

JSON_TYPE_MAP = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


class MCPToolExecutor:
    def __init__(self, client_manager: MCPClientManager):
        self.client_manager = client_manager

    def has_tools(self) -> bool:
        return self.client_manager.has_servers()

    def describe_tools_text(self, refresh: bool = False) -> str:
        return self.client_manager.describe_tools_text(refresh=refresh)

    def list_tool_infos(self, refresh: bool = False) -> list[MCPToolInfo]:
        return self.client_manager.list_tools_sync(refresh=refresh)

    async def alist_tool_infos(self, refresh: bool = False) -> list[MCPToolInfo]:
        return await self.client_manager.list_tools(refresh=refresh)

    def execute(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> str:
        return self.client_manager.call_tool_sync(server_name, tool_name, arguments or {})

    async def aexecute(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> str:
        return await self.client_manager.call_tool(server_name, tool_name, arguments or {})


def sanitize_name(text: str) -> str:
    """provider 侧工具名只接受 ASCII 字母数字与下划线，中文和连字符都要替换。"""
    return re.sub(r"[^a-zA-Z0-9_]", "_", str(text or "")).strip("_") or "tool"


def bound_tool_name(info: MCPToolInfo) -> str:
    """给模型看的工具名：带 server 前缀，避免多 server 同名冲突。"""
    return f"mcp_{sanitize_name(info.server_name)}_{sanitize_name(info.name)}"[:64]


class MCPToolRegistry:
    """维护 绑定名 → (server, 真实工具名) 的反查表。"""

    def __init__(self, infos: list[MCPToolInfo], *, generic: bool = False):
        self._map: dict[str, tuple[str, str]] = {}
        self._generic = {(info.server_name, info.name) for info in infos} if generic else set()
        if generic:
            return
        for info in infos:
            name = bound_tool_name(info)
            if name in self._map:
                raise ValueError("MCP 工具名归一化后冲突，请使用通用工具")
            self._map[name] = (info.server_name, info.name)

    def allows_generic(self, server_name: str, tool_name: str) -> bool:
        return (server_name, tool_name) in self._generic

    def resolve(self, bound_name: str) -> tuple[str, str] | None:
        return self._map.get(str(bound_name or ""))

    def __len__(self) -> int:
        return len(self._map)


def _build_args_schema(info: MCPToolInfo):
    """把 MCP 的 JSON Schema 动态转成 pydantic 模型。"""
    schema = info.input_schema or {}
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = set(schema.get("required") or [])

    fields: dict[str, tuple] = {}
    for key, spec in properties.items():
        field_type = JSON_TYPE_MAP.get(str((spec or {}).get("type", "")), Any)
        description = str((spec or {}).get("description", "") or "")
        if key in required:
            fields[key] = (field_type, Field(..., description=description))
        else:
            fields[key] = (field_type, Field(default=None, description=description))

    if not fields:
        fields = {"arguments": (dict, Field(default_factory=dict, description="工具入参"))}

    model_name = f"Args_{sanitize_name(info.server_name)}_{sanitize_name(info.name)}"[:80]
    try:
        return create_model(model_name, **fields)
    except Exception:
        return None


def build_mcp_tool(executor: MCPToolExecutor):
    """通用元工具：一个入口调任意 MCP 工具，作为逐工具绑定的兜底。"""

    @tool("mcp_call_tool")
    def mcp_call_tool(
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        """Call one configured MCP tool by server name and tool name."""
        return executor.execute(server_name, tool_name, arguments or {})

    return mcp_call_tool


def build_mcp_tools(
    executor: MCPToolExecutor, infos: list[MCPToolInfo] | None = None
) -> list[BaseTool]:
    """为每个 MCP 工具生成带真实入参 schema 的 LangChain 工具。"""
    tools: list[BaseTool] = []
    for info in infos or []:
        name = bound_tool_name(info)
        args_schema = _build_args_schema(info)
        server_name, real_tool = info.server_name, info.name

        async def _acall(_server: str = server_name, _tool: str = real_tool, **kwargs: Any) -> str:
            cleaned = {key: value for key, value in kwargs.items() if value is not None}
            return await executor.aexecute(_server, _tool, cleaned)

        def _call(_server: str = server_name, _tool: str = real_tool, **kwargs: Any) -> str:
            cleaned = {key: value for key, value in kwargs.items() if value is not None}
            return executor.execute(_server, _tool, cleaned)

        try:
            tools.append(
                StructuredTool.from_function(
                    coroutine=_acall,
                    func=_call,
                    name=name,
                    description=info.description or f"MCP tool {info.name} on {info.server_name}",
                    args_schema=args_schema,
                )
            )
        except Exception as exc:
            logger.warning("MCP 工具结构转换失败 (%s)", type(exc).__name__)
    return tools
