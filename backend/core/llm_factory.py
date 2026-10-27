"""统一的模型构造入口。

原先 `_build_chat_model` / `_build_light_model` 在 rag_service 与 history_store 各写一份，
容易漂移；集中到这里后，两条链路共用同一种初始化策略与同一个回退顺序。

选择顺序（有实测依据）：
1. `ChatOpenAI` 走 DashScope 的 OpenAI 兼容端点 —— 实测它是本项目里唯一能产出
   token 级增量的路径（同一模型 qwen-max：13 个增量块、TTFT 378ms）。
2. `init_chat_model(model_provider="tongyi")` —— LangChain v1 的统一入口。
3. `ChatTongyi` —— 社区实现兜底；实测其 `astream` 内部直接退化成 `ainvoke`，
   只会返回 1 个块，因此只作为可用性兜底而不是流式路径。
"""

from __future__ import annotations

import os

from core import config


def compatible_base_url() -> str:
    return os.getenv("DASHSCOPE_BASE_URL", "").strip()


def api_key() -> str:
    return os.getenv("DASHSCOPE_API_KEY", "").strip()


def use_compatible_mode() -> bool:
    """兼容端点需要 base_url 与密钥同时具备；否则回退原生 SDK。"""
    return bool(
        compatible_base_url()
        and api_key()
        and bool(getattr(config, "prefer_openai_compatible", True))
    )


def _is_light_model(model_name: str) -> bool:
    return str(model_name) == str(getattr(config, "light_model_name", ""))


def _temperature_for(model_name: str) -> float:
    if _is_light_model(model_name):
        return float(getattr(config, "light_model_temperature", 0.2))
    return float(getattr(config, "chat_model_temperature", 0.2))


def _thinking_for(model_name: str) -> bool:
    if _is_light_model(model_name):
        return bool(getattr(config, "light_enable_thinking", False))
    return bool(getattr(config, "chat_enable_thinking", False))


def build_chat_model(model_name: str, temperature: float | None = None):
    """按优先级构造 chat 模型；任何一层失败都继续降级，不抛给调用方。"""
    temp = _temperature_for(model_name) if temperature is None else temperature

    if use_compatible_mode():
        try:
            from langchain_openai import ChatOpenAI

            return ChatOpenAI(
                model=model_name,
                api_key=api_key(),
                base_url=compatible_base_url(),
                temperature=temp,
                streaming=True,
                max_retries=2,
                # enable_thinking 是 DashScope 专有参数，需要 extra_body 透传。
                extra_body={"enable_thinking": _thinking_for(model_name)},
            )
        except Exception as exc:
            print(f"[LLM] OpenAI 兼容端点不可用，回退 tongyi: {type(exc).__name__}: {exc}")

    try:
        from langchain.chat_models import init_chat_model

        return init_chat_model(model=model_name, model_provider="tongyi", temperature=temp)
    except Exception:
        from langchain_community.chat_models.tongyi import ChatTongyi

        return ChatTongyi(model=model_name)
