import os
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

BASE_DIR = str(PROJECT_ROOT)
data_directory = str(PROJECT_ROOT / "data")

md5_path = str(PROJECT_ROOT / "md5.text")

# Chroma
collection_name = "rag"
persist_directory = str(PROJECT_ROOT / "chroma_db")
chat_history_directory = str(PROJECT_ROOT / "chat_history")

# Spliter
chunk_size = 600
chunk_overlap = 150
chunk_overlap_articles = 0
separators = [
    "\\n第.{1,5}条\\s+",
    "\\n第.{1,5}章",
    "\\n\\n",
    "\\n",
    "。",
]

max_spliter_char_number = 1000

# Retrieval
retrieval_top_k = 5
retrieval_source_filter = ""
hybrid_vector_k = 20
hybrid_bm25_k = 20
hybrid_final_k = 6
hybrid_rrf_k = 60

# 精排（cross-encoder）：RRF 出候选后再用重排模型精排出最终证据
rerank_enabled = True
# 实测该账号可用：gte-rerank-v2 与 qwen3.7-text-rerank 均返回 200，gte-rerank 是 403。
rerank_model = os.getenv("RERANK_MODEL", "gte-rerank-v2")
rerank_candidate_k = 20  # 送去精排的候选数（RRF 输出会放宽到这里）
rerank_final_k = 6       # 精排后保留的证据数
rerank_timeout = 10

# 法条邻条扩展：命中某条后补齐同节内相邻条文，避免"只给半条链"
neighbor_expansion_enabled = True
neighbor_articles_per_side = 1
evidence_max_chars = 4000  # 扩展后总证据字符上限，防止 prompt 反向膨胀

# Backward compatible alias
similarity_threshold = retrieval_top_k

# 模型名可以被环境变量覆盖。
# 注意：原来硬编码的 qwen3-max / qwen-turbo 在当前账号上实测返回 404 "Model not exist"，
# 因此默认值改为该账号实际存在的型号；换账号时用 CHAT_MODEL_NAME / LIGHT_MODEL_NAME 覆盖即可。
embedding_model_name = os.getenv("EMBEDDING_MODEL_NAME", "text-embedding-v4")
# 主力推理模型，用于生成最终给用户的专业法律回答
chat_model_name = os.getenv("CHAT_MODEL_NAME", "qwen3.8-max")
# 轻量级推理模型，用于对话摘要、查询改写等轻量级内部任务
light_model_name = os.getenv("LIGHT_MODEL_NAME", "qwen3.8-flash")

# 是否优先走 DashScope 的 OpenAI 兼容端点（实测只有它能产出 token 级增量）。
prefer_openai_compatible = os.getenv("PREFER_OPENAI_COMPATIBLE", "1") != "0"
# 法律问答要的是稳定复现，显式给低温度（此前完全没设，走 provider 默认）。
chat_model_temperature = float(os.getenv("CHAT_TEMPERATURE", "0.2"))
light_model_temperature = float(os.getenv("LIGHT_TEMPERATURE", "0.2"))
# thinking 模型会先输出思考内容再给正文，实测把 qwen3.8-max 的首内容时间从 10427ms 压到 808ms。
# 对话式法律问答更看重响应感，默认关闭；要推理深度时用环境变量打开。
chat_enable_thinking = os.getenv("CHAT_ENABLE_THINKING", "0") == "1"
light_enable_thinking = os.getenv("LIGHT_ENABLE_THINKING", "0") == "1"

# Memory compression strategy config
# 1) 滑动窗口：保留最近 N 轮对话（1 轮 = 用户 1 条 + 助手 1 条）
memory_keep_recent_rounds = 3
# 2) 摘要触发：当累计轮数超过 M 时触发摘要压缩
memory_summary_trigger_rounds = 5
# 3) Token 预算：压缩后的历史消息估算 token 不超过该值
memory_history_max_tokens = 4000
# 4) 摘要最长字符数：约束摘要体积，防止反向膨胀
memory_summary_max_chars = 1500
# 5) 内部摘要开关：允许按环境快速关闭摘要，仅保留滑动窗口
memory_summary_enabled = True
# 6) 内部摘要消息前缀：用于程序识别，展示层可据此隐藏
memory_summary_tag = "[SESSION_SUMMARY]"
# 7) 压缩调试日志开关：为 True 时在控制台打印压缩过程信息
memory_compression_debug = True

# 生成与 Agent
# 多轮查询改写：把"那第二种情形呢"结合历史改写成可独立检索的问题再送进召回
query_rewrite_enabled = True
query_rewrite_min_history_messages = 2
query_rewrite_max_chars = 120
# 工具循环轮次上限（沿用原有 max_rounds=3 的语义，改为可配）
agent_max_tool_rounds = 3
# 每个 MCP 工具绑定真实入参 schema（False 则退回单个通用元工具）
mcp_per_tool_schema = True
# MCP 长驻连接（False 强制回到"每次调用新建子进程"的旧路径）
mcp_persistent = True

# API 与可观测性
# 未设置 API_AUTH_TOKEN 环境变量时鉴权关闭，本机开发行为不变
api_auth_enabled_env = "API_AUTH_TOKEN"
rate_limit_enabled = True
rate_limit_rps = 5           # 每个来源每秒请求数
rate_limit_burst = 10        # 令牌桶容量
request_trace_enabled = True # 每请求输出一行结构化 trace（JSON）


def build_session_config(session_id: str):
    return {
        "configurable": {
            "session_id": session_id,
        }
    }


session_config = build_session_config("user_001")
