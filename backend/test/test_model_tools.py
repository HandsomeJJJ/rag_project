"""模型构造与搜索工具的离线测试。"""

import os
import unittest
from unittest.mock import Mock, patch

import requests

from core import config, llm_factory
from servers import web_search_mcp as search


class TestChatModel(unittest.TestCase):
    def test_compatible_client_propagates_timeout_and_sampling_options(self):
        env = {
            "DASHSCOPE_API_KEY": "stub",
            "DASHSCOPE_BASE_URL": "https://example.invalid/v1",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch("langchain_openai.ChatOpenAI") as chat,
            patch.object(config, "prefer_openai_compatible", True),
        ):
            self.assertIs(llm_factory.build_chat_model("test", 0.3), chat.return_value)
        kwargs = chat.call_args.kwargs
        self.assertEqual(kwargs["timeout"], config.model_request_timeout)
        self.assertEqual(kwargs["temperature"], 0.3)
        self.assertTrue(kwargs["streaming"])

    def test_native_fallback_preserves_temperature_and_timeout(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "langchain.chat_models.init_chat_model",
                side_effect=ValueError("unsupported"),
            ),
            patch("langchain_community.chat_models.tongyi.ChatTongyi") as chat,
        ):
            llm_factory.build_chat_model(config.light_model_name)
        options = chat.call_args.kwargs["model_kwargs"]
        self.assertEqual(options["request_timeout"], config.model_request_timeout)
        self.assertEqual(options["temperature"], config.light_model_temperature)
        self.assertEqual(options["enable_thinking"], config.light_enable_thinking)


class TestWebSearch(unittest.TestCase):
    def test_results_keep_nested_text_and_decode_entities(self):
        html = """
            <a href="https://example.invalid/a" class="other result__a">示例 <b>标题</b></a>
            <a class="result__snippet">A &amp; B</a>
            <a class="result__a" href="https://example.invalid/b">标题 2</a>
            <a class="result__snippet">第二个结果</a>
        """
        with patch.object(search.requests, "get", return_value=Mock(text=html)):
            result = search.web_search("示例", max_results=1)
        self.assertEqual(
            result["results"],
            [
                {
                    "title": "示例 标题",
                    "snippet": "A & B",
                    "url": "https://example.invalid/a",
                }
            ],
        )

    def test_empty_and_failed_searches_are_distinguishable(self):
        with patch.object(search.requests, "get", return_value=Mock(text="<html></html>")):
            self.assertEqual(search.web_search("示例")["status"], "no_results")
        with patch.object(search.requests, "get", side_effect=requests.Timeout("sensitive query")):
            failure = search.web_search("sensitive query")
            self.assertEqual(failure["status"], "unavailable")
            self.assertNotIn("sensitive", str(failure))

    def test_request_rejects_overlong_query_before_network(self):
        with patch.object(search.requests, "get") as get:
            self.assertEqual(search.web_search("a" * 257)["status"], "invalid_query")
            get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
