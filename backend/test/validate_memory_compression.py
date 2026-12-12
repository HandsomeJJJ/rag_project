import os
import sys
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from langchain_core.messages import AIMessage, HumanMessage

from core import config
from memory import history_store as hs


@contextmanager
def temp_config(**kwargs):
    backup = {}
    for key, value in kwargs.items():
        backup[key] = getattr(config, key)
        setattr(config, key, value)
    try:
        yield
    finally:
        for key, value in backup.items():
            setattr(config, key, value)


def build_round_messages(rounds: int, chars_per_msg: int):
    messages = []
    for idx in range(1, rounds + 1):
        messages.append(HumanMessage(content=f"用户第{idx}轮:" + ("U" * chars_per_msg)))
        messages.append(AIMessage(content=f"助手第{idx}轮:" + ("A" * chars_per_msg)))
    return messages


def show_case(title: str, messages):
    compressed = hs._compress_messages(messages)
    total_tokens = hs._estimate_messages_tokens(compressed)
    rounds = sum(1 for m in compressed if m.type == "human")
    has_summary = any(hs._is_summary_message(m) for m in compressed)

    print("=" * 72)
    print(f"[CASE] {title}")
    print(f"压缩后消息数: {len(compressed)}")
    print(f"压缩后轮次数: {rounds}")
    print(f"是否包含摘要: {has_summary}")
    print(f"估算总 token: {total_tokens}")
    print("压缩后消息类型:", [m.type for m in compressed])


def run_file_history_demo():
    with tempfile.TemporaryDirectory() as tmpdir:
        with temp_config(chat_history_directory=tmpdir):
            for i in range(8):
                hs.commit_turn("chat_demo", f"Q{i}", f"A{i}", {}, expected_revision=i)
                context, rev = hs.load_context("chat_demo")
                print(
                    "轮次",
                    rev,
                    "完整记录",
                    len(hs.get_session("chat_demo")["messages"]),
                    "上下文",
                    len(context),
                    "是否有摘要",
                    any(hs._is_summary_message(m) for m in context),
                )


def main():
    with temp_config(
        memory_summary_enabled=True,
        memory_summary_tag="[SESSION_SUMMARY]",
    ):
        # 通过 mock 固定摘要输出，避免验证时依赖外部模型服务。
        with patch(
            "memory.history_store._summarize_messages",
            return_value="[mock] 这是压缩摘要",
        ):
            show_case("短会话，不触发摘要", build_round_messages(rounds=3, chars_per_msg=20))
            show_case("达到阈值，触发摘要", build_round_messages(rounds=8, chars_per_msg=20))

        with patch("memory.history_store._summarize_messages", return_value="[mock] 短摘要"):
            with temp_config(memory_history_max_tokens=180):
                show_case(
                    "超预算，只压缩模型上下文",
                    build_round_messages(rounds=10, chars_per_msg=120),
                )

        with patch("memory.history_store._summarize_messages", return_value="[mock] 增量摘要"):
            run_file_history_demo()

    print("=" * 72)
    print("验证完成：你可以根据输出确认摘要触发、轮次保留、预算裁剪行为。")


if __name__ == "__main__":
    main()
