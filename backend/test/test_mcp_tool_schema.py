"""MCP 工具 schema 绑定与长驻连接的测试。

其中长驻连接用例会真的起一个 stdio 子进程（`test/echo_mcp_server.py`），
它不联网，因此在 CI 里可安全运行。
"""

import asyncio
import os
import sys
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.mcp_client import (
    MCPClientManager,
    MCPServerConnection,
    MCPServerSpec,
    MCPToolInfo,
)
from agent.tool_executor import (
    MCPToolRegistry,
    _build_args_schema,
    bound_tool_name,
    build_mcp_tools,
    sanitize_name,
)

ECHO_SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "echo_mcp_server.py")


def sample_tool_info() -> MCPToolInfo:
    return MCPToolInfo(
        server_name="web-search",
        name="web_search",
        description="Search the web and return a compact result list.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词"},
                "max_results": {"type": "integer", "description": "返回条数"},
                "filters": {"type": "object"},
            },
            "required": ["query"],
        },
    )


class TestToolSchemaBinding(unittest.TestCase):
    def test_bound_name_is_provider_safe(self):

        name = bound_tool_name(sample_tool_info())
        self.assertEqual(name, "mcp_web_search_web_search")
        self.assertRegex(name, r"^[a-zA-Z0-9_]{1,64}$")
        # 中文与连字符都不能出现在工具名里，否则 bind_tools 会被 provider 拒绝。
        self.assertRegex(sanitize_name("中文名-with—weird"), r"^[a-zA-Z0-9_]*$")

    def test_registry_resolves_bound_name_back_to_server_and_tool(self):
        registry = MCPToolRegistry([sample_tool_info()])
        self.assertEqual(
            registry.resolve("mcp_web_search_web_search"), ("web-search", "web_search")
        )
        self.assertIsNone(registry.resolve("unknown"))
        self.assertEqual(len(registry), 1)

    def test_args_schema_keeps_types_and_requiredness(self):
        model = _build_args_schema(sample_tool_info())
        self.assertIsNotNone(model)
        fields = model.model_fields
        self.assertIs(fields["query"].annotation, str)
        self.assertTrue(fields["query"].is_required())
        self.assertTrue(fields["max_results"].is_required() is False)
        self.assertIn("关键词", str(fields["query"].description))

    def test_empty_schema_still_builds_a_tool(self):
        info = MCPToolInfo(server_name="s", name="t", description="", input_schema={})
        tools = build_mcp_tools(FakeExecutor(), [info])
        self.assertEqual(len(tools), 1)
        self.assertIsNotNone(tools[0].args_schema)

    def test_build_mcp_tools_returns_structured_tools(self):
        tools = build_mcp_tools(FakeExecutor(), [sample_tool_info()])
        self.assertEqual(len(tools), 1)
        tool = tools[0]
        self.assertEqual(tool.name, "mcp_web_search_web_search")
        self.assertIn("Search the web", tool.description)


class FakeExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, server_name, tool_name, arguments=None):
        self.calls.append((server_name, tool_name, arguments))
        return "sync-result"

    async def aexecute(self, server_name, tool_name, arguments=None):
        self.calls.append((server_name, tool_name, arguments))
        return "async-result"


class TestManagerDegradation(unittest.TestCase):
    def test_no_servers_start_returns_false(self):
        manager = MCPClientManager([])
        self.assertFalse(manager.start())
        self.assertFalse(manager.has_live_servers())
        self.assertFalse(manager.has_servers())

    def test_describe_tools_text_without_tools(self):
        manager = MCPClientManager([])
        self.assertIn("没有配置可用", manager.describe_tools_text())

    def test_python_command_resolves_to_current_interpreter(self):
        spec = MCPServerSpec.from_mapping(
            {"name": "echo", "command": "python", "args": [ECHO_SERVER]}
        )
        self.assertEqual(spec.command, sys.executable)

    def test_explicit_python_is_preserved(self):
        spec = MCPServerSpec.from_mapping({"name": "test", "command": "/custom/venv/bin/python"})
        self.assertEqual(spec.command, "/custom/venv/bin/python")

    def test_async_description_without_servers(self):
        async def drive():
            manager = MCPClientManager([])
            self.assertIn("没有配置可用", await manager.adescribe_tools_text())
            self.assertIn("没有配置可用", manager.describe_tools_text())

        asyncio.run(drive())

    def test_handshake_timeout_recovers_and_uses_same_context_owner(self):
        tasks = []

        @asynccontextmanager
        async def stalled(spec):
            tasks.append(asyncio.current_task())
            try:
                await asyncio.sleep(30)
                yield None
            finally:
                tasks.append(asyncio.current_task())

        async def drive():
            conn = MCPServerConnection(MCPServerSpec("fake", "noop"), call_timeout=0.02)
            with patch("agent.mcp_client._open_session", stalled):
                with self.assertRaises(asyncio.TimeoutError):
                    await conn.start()
                self.assertFalse(conn.healthy)
                await conn.stop()

        asyncio.run(drive())
        self.assertEqual(len(tasks), 2)
        self.assertIs(tasks[0], tasks[1])

    def test_resolution_can_be_disabled(self):
        os.environ["MCP_RESOLVE_PYTHON"] = "0"
        try:
            spec = MCPServerSpec.from_mapping({"name": "echo", "command": "python3", "args": []})
            self.assertEqual(spec.command, "python3")
        finally:
            os.environ.pop("MCP_RESOLVE_PYTHON", None)


class TestPersistentConnection(unittest.TestCase):
    """真实起一个 stdio MCP 子进程验证长驻连接（不联网）。"""

    def setUp(self):
        try:
            import mcp  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("mcp SDK 未安装")
        self.manager = MCPClientManager(
            [
                MCPServerSpec.from_mapping(
                    {"name": "echo", "command": "python", "args": [ECHO_SERVER]}
                )
            ]
        )

    def tearDown(self):
        self.manager.shutdown()

    def test_start_lists_tools_and_call_is_reusable(self):
        self.assertTrue(self.manager.start())
        self.assertEqual(self.manager.live_server_names(), ["echo"])

        tools = self.manager.list_tools_sync()
        self.assertEqual([tool.name for tool in tools], ["echo"])
        self.assertEqual(tools[0].qualified_name, "echo.echo")

        first = self.manager.call_tool_sync("echo", "echo", {"text": "hi", "repeat": 2})
        second = self.manager.call_tool_sync("echo", "echo", {"text": "yo"})
        self.assertEqual(first, "hi|hi")
        self.assertEqual(second, "yo")

    def test_async_call_from_a_running_loop(self):
        self.assertTrue(self.manager.start())

        async def drive():
            return await self.manager.call_tool("echo", "echo", {"text": "async", "repeat": 3})

        self.assertEqual(asyncio.run(drive()), "async|async|async")

    def test_refresh_closes_previous_owner_and_propagates_timeout(self):
        with patch.dict(os.environ, {"MCP_CALL_TIMEOUT": "5.5"}):
            self.assertTrue(self.manager.start())
        conn = self.manager._pool.connections["echo"]
        old_owner = conn._owner
        self.assertEqual(conn.call_timeout, 5.5)
        with self.assertNoLogs("agent.mcp_client", level="WARNING"):
            self.assertIn(
                "echo.echo",
                asyncio.run(self.manager.adescribe_tools_text(refresh=True)),
            )
            self.assertTrue(old_owner.done())
            self.assertIsNot(old_owner, conn._owner)
            self.assertEqual(
                self.manager.call_tool_sync("echo", "echo", {"text": "again"}), "again"
            )
            self.manager.shutdown()
        self.assertFalse(conn.healthy)

    def test_ephemeral_on_running_loop_and_cached_description(self):
        manager = MCPClientManager(self.manager.servers, persistent=False)

        async def drive():
            catalog = await manager.adescribe_tools_text()
            self.assertIn("echo.echo", catalog)
            with patch.object(
                manager, "_list_tools_ephemeral", side_effect=AssertionError("重复调用")
            ):
                self.assertEqual(await manager.adescribe_tools_text(), catalog)
                self.assertEqual(manager.describe_tools_text(), catalog)
            self.assertEqual(await manager.call_tool("echo", "echo", {"text": "ok"}), "ok")

        asyncio.run(drive())

    def test_unknown_server_raises(self):
        self.assertTrue(self.manager.start())
        with self.assertRaises(KeyError):
            self.manager.call_tool_sync("nope", "echo", {})

    def test_shutdown_is_idempotent_and_clears_live(self):
        self.assertTrue(self.manager.start())
        self.manager.shutdown()
        self.manager.shutdown()
        self.assertEqual(self.manager.live_server_names(), [])


if __name__ == "__main__":
    unittest.main()
