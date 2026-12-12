import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

data_directory = str(PROJECT_ROOT / "data")


# Chroma
collection_name = os.getenv("CHROMA_COLLECTION", "rag")
persist_directory = os.getenv("CHROMA_DIR", str(PROJECT_ROOT / "chroma_db"))
chat_history_directory = os.getenv("CHAT_HISTORY_DIR", str(PROJECT_ROOT / "chat_history"))

# 分块与共享上传限制
chunk_size = 600
chunk_overlap_articles = 0
upload_max_bytes = 20 * 1024 * 1024
retrieval_timeout = max(0.1, float(os.getenv("RETRIEVAL_TIMEOUT", "10")))
rag_max_concurrency = max(1, int(os.getenv("RAG_MAX_CONCURRENCY", "4")))
model_request_timeout = max(1.0, float(os.getenv("MODEL_REQUEST_TIMEOUT", "60")))

# Retrieval
retrieval_source_filter = os.getenv("RETRIEVAL_SOURCE_FILTER", "")
hybrid_vector_k = 20
hybrid_bm25_k = 20
hybrid_final_k = 6
hybrid_rrf_k = 60

# 精排（cross-encoder）：RRF 出候选后再用重排模型精排出最终证据
rerank_enabled = os.getenv("RERANK_ENABLED", "1") != "0"
rerank_model = os.getenv("RERANK_MODEL", "gte-rerank-v2")
rerank_candidate_k = 20  # 送去精排的候选数（RRF 输出会放宽到这里）
rerank_timeout = 10

# 法条邻条扩展：命中某条后补齐同节内相邻条文，避免"只给半条链"
neighbor_expansion_enabled = os.getenv("NEIGHBOR_EXPANSION_ENABLED", "1") != "0"
neighbor_articles_per_side = 1
evidence_max_chars = 4000  # 扩展后总证据字符上限，防止 prompt 反向膨胀


# 模型名可以被环境变量覆盖。
embedding_model_name = os.getenv("EMBEDDING_MODEL_NAME", "text-embedding-v4")
# 主力推理模型，用于生成最终给用户的专业法律回答
chat_model_name = os.getenv("CHAT_MODEL_NAME", "qwen3.8-max")
# 轻量级推理模型，用于对话摘要、查询改写等轻量级内部任务
light_model_name = os.getenv("LIGHT_MODEL_NAME", "qwen3.8-flash")

# 是否优先走 DashScope 的 OpenAI 兼容端点（实测只有它能产出 token 级增量）。
prefer_openai_compatible = os.getenv("PREFER_OPENAI_COMPATIBLE", "1") != "0"
chat_model_temperature = float(os.getenv("CHAT_TEMPERATURE", "0.2"))
light_model_temperature = float(os.getenv("LIGHT_TEMPERATURE", "0.2"))
chat_enable_thinking = os.getenv("CHAT_ENABLE_THINKING", "0") == "1"
light_enable_thinking = os.getenv("LIGHT_ENABLE_THINKING", "0") == "1"

# Memory compression strategy config
# 1) 滑动窗口：保留最近 N 轮对话（1 轮 = 用户 1 条 + 助手 1 条）
memory_keep_recent_rounds = 3
# 2) 构造上下文时未摘要轮次达到阈值，或预算不足时，更新增量摘要
memory_summary_trigger_rounds = 5
# 3) Token 预算：压缩后的历史消息估算 token 不超过该值
memory_history_max_tokens = 4000
# 4) 摘要最长字符数：约束摘要体积，防止反向膨胀
memory_summary_max_chars = 1500
# 5) 内部摘要开关：允许按环境快速关闭摘要，仅保留滑动窗口
memory_summary_enabled = os.getenv("MEMORY_SUMMARY_ENABLED", "1") != "0"
# 6) 内部摘要消息前缀：用于程序识别，展示层可据此隐藏
memory_summary_tag = "[SESSION_SUMMARY]"
# 7) 仅记录计数，不记录问题与答案正文
memory_compression_debug = os.getenv("MEMORY_DEBUG", "0") == "1"

# 生成与 Agent
# 多轮查询改写：把"那第二种情形呢"结合历史改写成可独立检索的问题再送进召回
query_rewrite_enabled = os.getenv("QUERY_REWRITE_ENABLED", "1") != "0"
query_rewrite_min_history_messages = 2
query_rewrite_max_chars = 120
# 工具循环轮次上限（沿用原有 max_rounds=3 的语义，改为可配）
agent_max_tool_rounds = 3
# 每个 MCP 工具绑定真实入参 schema（False 则退回单个通用元工具）
mcp_per_tool_schema = True
# MCP 长驻连接（False 强制回到"每次调用新建子进程"的旧路径）
mcp_persistent = os.getenv("MCP_PERSISTENT", "1") != "0"

# API 与可观测性
# 未配置管理员和用户令牌时鉴权关闭，本机开发行为不变
api_auth_enabled_env = "API_AUTH_TOKEN"
rate_limit_enabled = True
rate_limit_rps = 5  # 每个来源每秒请求数
rate_limit_burst = 10  # 令牌桶容量
request_trace_enabled = os.getenv("RAG_TRACE", "1") != "0"  # 每请求输出一行结构化 trace（JSON）

# 默认只做本地核验，显式开启才会把本轮回答及证据发给轻量模型复核。
answer_review_enabled = os.getenv("ANSWER_REVIEW_ENABLED", "0") == "1"
