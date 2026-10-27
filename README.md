# 法律智能问答助手（RAG + 混合召回 + 记忆压缩）

本项目是一个面向法律问答场景的本地 RAG 系统。核心由 Chroma 向量检索、BM25 关键词检索、RRF 融合、cross-encoder 精排、Qwen、Agent/MCP 与会话记忆组成。入口是 Vue3 + FastAPI 前后端分离；原 Streamlit 页面保留，用作算法 Demo/调试界面。

Embedding + BM25 混合召回 -> RRF 融合 -> 精排与邻条扩展 -> Qwen 判断是否调用 MCP -> 生成最终答案（token 级流式）

## 1.项目功能

- 文档入库：法律文本预处理、按“编/章/节/条”结构化分块（超长条再按款/项二级切分）、向量化并持久化到 Chroma。
  `backend/ingestion/legal_preprocess.py::preprocess_legal_text`，
  `backend/ingestion/legal_chunker.py::parse_legal_article_units` / `build_chunks_from_article_units` / `split_long_article`，`backend/ingestion/ingest_service.py::KnowledgeBaseService.upload_by_str`
- 混合召回：向量检索 + BM25 并行召回，RRF 融合出候选后交给 cross-encoder 精排，再按条号做同章节邻条扩展；BM25 索引按内容指纹失效。
  `backend/retrieval/hybrid_retriever.py::HybridRetrieverService.retrieve` / `rrf_fuse` / `_corpus_fingerprint`，
  `backend/retrieval/reranker.py::rerank_documents`，`backend/retrieval/neighbor_expansion.py::expand_with_neighbors`
- 生成回答：使用通义千问大模型按法律模板输出结构化回复，多轮对话时先做一次检索侧查询改写。
  `backend/generation/rag_service.py::RagService._run_agent_stream` / `_build_chain` / `_rewrite_query`，`backend/core/llm_factory.py::build_chat_model`
- 调用外部 MCP 工具：可连接外部 MCP Server 扩展能力（如搜索、数据库查询）；工具按各自的 JSON Schema 绑定给模型，连接长驻复用，失败时逐级降级。
  `backend/agent/mcp_client.py::MCPClientManager` / `MCPServerConnection` / `MCPConnectionPool`，
  `backend/agent/tool_executor.py::build_mcp_tools` / `MCPToolRegistry`
- 会话管理：Vue 聊天页支持新建、切换、搜索、重命名、置顶和删除会话；标题、置顶状态与对话历史持久化（原子写 + `.lock` 互斥）。首次提问生成默认标题，手动标题不会被覆盖。
  `backend/api/main.py`，`backend/app/streamlit_chat.py::new_session_id` / `load_messages_from_history` / `_consume_query_action`，`backend/memory/history_store.py::list_session_ids` / `toggle_session_pinned` / `delete_history` / `_atomic_write`
- 消息操作：支持 **token 级 SSE 流式**回答、停止接收、复制 Markdown 原文、重新生成回答，以及答案引用溯源（`event: sources`）；原 Streamlit 页面仍可用于算法调试。
  `backend/generation/citations.py::extract_citations`，`frontend/src/App.vue::streamQuestion`
- 记忆压缩：滑动窗口 + 摘要压缩 + Token 预算裁剪。
  `backend/memory/history_store.py::_compress_messages` / `_summarize_messages` / `FileChatMessageHistory.add_messages`
- 接口治理与可观测性：可选令牌鉴权、进程内令牌桶限流、每请求一行结构化 trace（`RAG_TRACE`）。
  `backend/api/main.py::require_token` / `TokenBucket` / `_trace`

当前模型配置（均可用环境变量覆盖，见第 4 节）：

- 主回答模型：`qwen3.8-max`
- 轻量摘要/改写模型：`qwen3.8-flash`
- 精排模型：`gte-rerank-v2`
- 向量模型：`text-embedding-v4`

> 注：原先硬编码的 `qwen3-max` / `qwen-turbo` 在当前 DashScope 账号上实测返回 404 `Model not exist`，因此默认值已换成本账号实际存在的型号；换账号时改环境变量即可，不必改代码。
- 向量模型：`text-embedding-v4`

前端页面预览：
![alt text](image/演示02.png)

## 2. 项目目录结构

```txt
├── backend/
│   ├── api/              # FastAPI 路由、SSE 流式、鉴权与限流
│   ├── agent/            # Agent、MCP 长驻连接池与工具桥接
│   ├── app/              # 保留的 Streamlit Demo
│   ├── core/             # 配置与项目根目录数据路径
│   ├── generation/       # RagService、引用溯源
│   ├── infra/            # Chroma 向量库封装
│   ├── ingestion/        # 文档预处理、分块和入库
│   ├── memory/           # 会话历史与记忆压缩
│   ├── retrieval/        # Hybrid Retrieval / RRF / 精排 / 邻条扩展
│   ├── servers/          # MCP Server 实现
│   ├── test/             # 63 个离线单测与调试脚本
│   ├── Dockerfile
│   ├── requirements.txt
│   └── requirements-dev.txt   # 覆盖率等开发依赖
├── frontend/
│   ├── src/              # Vue 聊天页、会话列表和 API 调用
│   ├── package.json      # 前端依赖与 dev/build 脚本
│   ├── vite.config.*     # Vite 配置
│   └── Dockerfile        # Vite 构建 + Nginx 静态托管（仅托管 dist，无 API 代理）
├── .github/workflows/    # CI（后端单测 + 覆盖率 + 前端构建）
├── data/                 # 原始法律文本和知识文件
├── chroma_db/            # Chroma 持久化目录
├── chat_history/         # 会话持久化目录
├── mcp_servers.json      # MCP Server 配置
├── .env                  # 本地环境变量（不提交）
├── .dockerignore
├── .gitignore
├── docker-compose.yml
└── README.md
```

## 3. 环境准备

建议 Python 3.10 或 3.11，前端需要 Node.js 18 或更新版本及 npm。以下命令均从项目根目录执行；Windows 示例使用 PowerShell，macOS/Linux 示例使用 bash/zsh。

### 3.1 使用 uv（推荐）

```powershell
uv venv --python 3.11 backend/.venv
backend\.venv\Scripts\Activate.ps1
uv pip install -r backend/requirements.txt
```

macOS/Linux：

```bash
uv venv --python 3.11 backend/.venv
source backend/.venv/bin/activate
uv pip install -r backend/requirements.txt
```

### 3.2 使用 pip

```powershell
python -m venv backend/.venv
backend\.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt
```

macOS/Linux：

```bash
python3 -m venv backend/.venv
source backend/.venv/bin/activate
python -m pip install -r backend/requirements.txt
```

## 4. 环境变量

在项目根目录创建 `.env`：

```env
DASHSCOPE_API_KEY=sk-你的真实密钥
DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
ANONYMIZED_TELEMETRY=False
MCP_SERVER_CONFIG_PATH=./mcp_servers.json

# 可选：覆盖默认模型与采样参数（不写就用括号里的默认值）
# CHAT_MODEL_NAME=qwen3.8-max
# LIGHT_MODEL_NAME=qwen3.8-flash
# RERANK_MODEL=gte-rerank-v2
# EMBEDDING_MODEL_NAME=text-embedding-v4
# CHAT_TEMPERATURE=0.2
# CHAT_ENABLE_THINKING=0          # 置 1 打开思考模型（首内容延迟显著增加）

# 可选：接口鉴权与 MCP 行为
# API_AUTH_TOKEN=                 # 不设则接口完全不校验（本机开发零摩擦）
# MCP_CALL_TIMEOUT=30
# MCP_RESOLVE_PYTHON=1            # 把配置里的裸 python 解析成当前解释器
```

MCP 配置可由 `MCP_SERVER_CONFIG_PATH` 指定；未指定时程序默认读取项目根目录的 `mcp_servers.json`。
请勿将真实密钥提交到 Git。MCP Server 若需要额外密钥，可放在该 Server 配置的 `env` 字段中。

## 5. MCP 外部工具配置

MCP 用于把外部能力接进来，例如网页搜索、MySQL、企业信息查询等。当前实现默认使用 `stdio` 方式连接 MCP Server。

### 5.1 配置文件格式

`mcp_servers.json` 示例：

```json
{
  "servers": [
    {
      "name": "web-search",
      "command": "python",
      "args": ["servers/web_search_mcp.py"],
      "cwd": "backend",
      "env": {
        "SEARCH_API_KEY": "replace-me"
      },
      "transport": "stdio"
    }
  ]
}
```

### 5.2 可用字段

- `name`: MCP Server 名称。
- `command`: 启动 MCP Server 的命令。
- `args`: 命令参数数组。
- `env`: 进程环境变量。
- `cwd`: 可选工作目录。
- `transport`: 目前使用 `stdio`。

### 5.3 启用方式

- 方式一：把配置文件保存为项目根目录的 `mcp_servers.json`。
- 方式二：在 `.env` 里设置 `MCP_SERVER_CONFIG_PATH` 指向任意配置文件。
- 方式三：将完整 JSON 放进 `MCP_SERVERS_JSON` 环境变量。

如果未配置 MCP，系统会自动退回到“本地检索 + 生成”的模式。

## 6. 启动方式

### 6.1 启动 FastAPI 后端

先按第 3 节创建并安装 `backend/.venv`，在项目根目录准备 `.env` 并配置 `DASHSCOPE_API_KEY`。之后在项目根目录执行：

```bash
source backend/.venv/bin/activate
cd backend
uvicorn api.main:app --host 0.0.0.0 --port 8000 --reload
```

PowerShell 可从项目根目录运行 `backend\.venv\Scripts\Activate.ps1`，然后执行 `cd backend` 和上述 `uvicorn` 命令。启动后可访问 `http://localhost:8000/docs` 查看接口文档、访问 `http://localhost:8000/health` 检查服务。MCP 配置里写裸 `python`/`python3` 时会被解析成当前解释器（`MCP_RESOLVE_PYTHON=0` 可关闭），因此**不激活 venv 也能起 MCP Server**，不再依赖 PATH 里恰好是哪一个 python。

主要接口：`GET /health`、`GET /sessions`、`PATCH /sessions/{session_id}`、`DELETE /sessions/{session_id}`、`POST /sessions/{session_id}/pin`、`POST /chat` 和 `POST /upload`（UTF-8 TXT，单文件上限 20 MB）。`/chat` 走 SSE，事件共 6 类：`session`（回权威会话 id）、无名 `data`（文本增量，token 级）、`sources`（引用溯源）、`trace`（本次链路指标）、`error`、`done`；支持通过 `regenerate_message_index` 请求重新生成并替换对应回答，客户端 abort 时该轮问答不写入历史。应用启动时初始化一次 `RagService` 和 `KnowledgeBaseService`（含 MCP 长驻连接，停止时随 lifespan 回收）。可用 `CORS_ORIGINS` 配置允许的前端源；设置 `API_AUTH_TOKEN` 后所有接口要求 `Authorization: Bearer <token>` 或 `x-api-key`，未设置则完全不校验。

### 6.2 启动 Vue3 前端

另开终端：

```bash
cd frontend
npm install
npm run dev
```

访问 `http://localhost:5173`。开发服务器默认请求 `http://localhost:8000`；其他后端地址可通过 `VITE_API_BASE_URL` 配置。
首次安装依赖后可用 `npm run build` 检查并生成生产静态文件；开发联调时确保 FastAPI 已在 8000 端口启动。

### 6.3 启动保留的 Streamlit Demo

在仓库根目录激活 `backend/.venv` 后：

```bash
cd backend
streamlit run app/streamlit_upload.py
# 或
streamlit run app/streamlit_chat.py
```

### 6.4 Docker Compose

在仓库根目录准备 `.env`（至少包含 `DASHSCOPE_API_KEY`），然后运行：

```bash
docker compose up --build -d
docker compose logs -f backend
```

Vue 页面访问 `http://localhost:8080`，API 健康检查访问 `http://localhost:8000/health`。后端镜像从 `./backend` 构建，前端镜像从 `./frontend` 构建；Compose 将根目录的 `data/`、`chroma_db/`、`chat_history/`、`mcp_servers.json` 及 `md5.text` 挂载给后端。

> **当前实际形态**：前端 Nginx 只托管构建出的静态 `dist`，**没有 `/api` 反向代理**（仓库里没有 `frontend/nginx.conf`，`frontend/Dockerfile` 也不 COPY 它）。浏览器按 `VITE_API_BASE_URL`（默认 `http://localhost:8000`）**跨域直连后端**，靠后端 `CORS_ORIGINS` 放行。所以宿主机浏览器能访问，但把前端暴露给别人时，对方浏览器会去连它自己的 `localhost:8000` —— 那种场景必须显式设置 `VITE_API_BASE_URL`。若要补代理，需要新增含 `location /api { proxy_pass http://backend:8000; proxy_buffering off; }` 的 nginx.conf 并在 Dockerfile 里 COPY（`proxy_buffering off` 对 SSE 是必需的）。查看前端和后端日志可分别运行 `docker compose logs -f frontend` 与 `docker compose logs -f backend`。关闭服务：

```bash
docker compose down
```

## 7. 关键配置说明

配置文件：`backend/core/config.py`

### 7.1 检索相关

- `hybrid_vector_k`: 向量召回候选数（当前 20）
- `hybrid_bm25_k`: BM25 召回候选数（当前 20）
- `hybrid_final_k`: 精排/融合后最终证据数（当前 6）
- `hybrid_rrf_k`: RRF 融合参数（当前 60）
- `rerank_enabled` / `rerank_candidate_k` / `rerank_model`: 是否精排、送精排的候选数（20）、精排型号
- `neighbor_expansion_enabled` / `neighbor_articles_per_side`: 是否做邻条扩展、两侧各扩几条（1）
- `evidence_max_chars`: 扩展后证据总上限（4000 字），装不下就不扩
- `query_rewrite_enabled` / `query_rewrite_min_history_messages` / `query_rewrite_max_chars`: 多轮检索式改写及其阈值

### 7.2 模型与生成相关

- `chat_model_name` / `light_model_name`: 主模型与轻量模型（`CHAT_MODEL_NAME` / `LIGHT_MODEL_NAME` 可覆盖）
- `chat_model_temperature` / `light_model_temperature`: 显式采样温度（默认 0.2，法律问答要可复现）
- `chat_enable_thinking` / `light_enable_thinking`: 思考模式开关（默认关；打开会显著抬高首内容延迟）
- `prefer_openai_compatible`: 优先走 DashScope OpenAI 兼容端点（`ChatTongyi.astream` 实测不出真增量，必须靠它做 token 级流式）
- `agent_max_tool_rounds`: 工具循环上限（3 轮，用尽后强制收敛一次）
- `mcp_persistent`: 是否使用长驻 MCP 连接（默认开，起不来自动退回按调用新建会话）

### 7.3 记忆压缩相关

- `memory_keep_recent_rounds`: 保留最近轮次（当前 3）
- `memory_summary_trigger_rounds`: 摘要触发轮次（当前 5）
- `memory_history_max_tokens`: 历史 token 预算（当前 4000）
- `memory_summary_max_chars`: 摘要最大字符（当前 1500）
- `memory_summary_enabled`: 是否启用摘要
- `memory_summary_tag`: 内部摘要标识
- `memory_compression_debug`: 是否打印压缩日志（当前开启）

### 7.4 接口治理相关

- `api_auth_enabled_env`: 鉴权开关的环境变量名（默认 `API_AUTH_TOKEN`）；**未设置时所有接口不校验**，设置后接受 `Authorization: Bearer <token>` 或 `x-api-key`
- `rate_limit_enabled` / `rate_limit_rps` / `rate_limit_burst`: 进程内令牌桶（默认 5 rps / 突发 10），多 worker 不共享
- `RAG_TRACE`：每请求一行 JSON，含 `evidence_chunks`、`expanded_chunks`、`reranked`、`rewritten`、`search_query`、`tool_rounds`、`mcp_live`、`latency_ms`、`aborted`，同时经 `event: trace` 发给前端（仅 dev 模式渲染）

## 8. 记忆压缩策略（当前实现）

在 `backend/memory/history_store.py` 中执行：

1. 识别内部摘要消息与普通对话消息。
2. 普通消息按用户发言切分轮次。
3. 优先保留最近 N 轮。
4. 达到触发阈值时，将更早轮次交给轻量模型（默认 `qwen3.8-flash`）做增量摘要。
5. 重建为“摘要 + 最近轮次”。
6. 若超 Token 预算，按轮次删除最近窗口中最旧轮，直到满足预算或仅剩 1 轮。

说明：内部摘要对模型可见、对用户界面不可见（聊天页已过滤）。

## 9. 测试与验证

### 9.1 单元测试

63 个用例全部离线（不联网、不需要密钥，模型与外部依赖均打桩或走临时目录）：

```powershell
cd backend
python -m unittest discover -s test -p "test_*.py" -v
```

覆盖率（可选，先装开发依赖）：

```powershell
cd backend
pip install -r requirements-dev.txt
python -m coverage run -m unittest discover -s test -p "test_*.py"
python -m coverage report
```

CI 在 `.github/workflows/ci.yml`：后端单测 + 覆盖率 + 前端 `npm run build`。

### 9.2 行为演示（打印压缩行为）

```powershell
cd backend
python test/validate_memory_compression.py
```

## 10. 免责声明

本项目输出仅用于学习与技术验证，不构成正式法律意见。涉及真实法律事务请咨询持证律师。
