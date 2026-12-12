# 法律问答助手

Vue 3 + FastAPI，支持流式回答、逐条核验引用、搜索历史和上传法条。明确法名和条号时优先直查，其他问题走 Chroma 与 BM25 并行召回、RRF 融合、可选精排和邻条补充。实现要点见[项目速记](RAG面试准备.md)。

## 本机启动

从项目根目录操作。新环境用 Python 3.11、Node 20。已有虚拟环境跳过创建，更新依赖即可。**旧版升级前**，先将 `chat_history/` 和 `chroma_db/` 复制到仓库外，本版已解除运行文件的 Git 跟踪。

```bash
cp -n .env.example .env
python3.11 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt
(cd frontend && npm ci)
```

在根目录 `.env` 填入 `DASHSCOPE_API_KEY`，按账号可用模型设置 `CHAT_MODEL_NAME` 和 `LIGHT_MODEL_NAME`。**新克隆不含数据库**，首次使用先按下节建库。已有 `rag_v2` 的本机跳过建库。

```bash
# 终端一
(cd backend && .venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 8000 --no-access-log)
# 终端二
(cd frontend && npm run dev)
```

打开 [聊天页](http://localhost:5173) 或 [API 文档](http://127.0.0.1:8000/docs)。Vite 和 Nginx 都将同源 `/api/` 转给后端。可用“《劳动法》第一条”检查引用，正常问答会调用模型。

**聊天操作**　新打开页面默认进入新会话。示例只填入输入框，确认后再发送。电脑上用 Enter 发送、Shift + Enter 换行、⌘ / Ctrl + K 搜索会话。手机从左上角打开侧栏。切换会话时各自保留草稿，刷新页面或切换身份会清空草稿。展开回答下方的「引用条文」可核对原文。管理员可从侧栏底部上传文件到共享知识库。

- **Docker** 在根目录运行 `docker compose up -d --build`，打开 [本机 8080](http://127.0.0.1:8080)。用 `docker compose down` 停止。仅用 Docker 建库时，在下面命令中把 `.venv/bin/python` 换成 `docker compose run --rm backend python`，从根目录执行。
- **Streamlit 备用入口** 在 `backend/` 运行 `.venv/bin/python -m streamlit run app/streamlit_chat.py --server.address 127.0.0.1`。同一份嵌入式 Chroma 一次只用一种服务入口，FastAPI 保持单进程。

## 建库、更新与回滚

先停服务并备份 `chroma_db/` 和 `chat_history/`。以下在 `backend/` 执行，目标集合名必须与当前集合不同。

```bash
# 首次建库，.env 中保留默认 rag，先预览，再按需写入
.venv/bin/python -m ingestion.rebuild --collection rag_v2
.venv/bin/python -m ingestion.rebuild --collection rag_v2 --apply

# 已有 rag_v2 时，示例为离线复用，缺向量就停止
.venv/bin/python -m ingestion.rebuild --collection rag_v3 --reuse-from rag_v2 --apply --reuse-only
```

- 默认只预览。单用 `--apply` 会付费生成缺失向量。复用要求模型和正文均相同。旧库缺模型标记时，须确认原模型后再加 `--legacy-model text-embedding-v4`。
- 看到校验通过后，将 `.env` 的 `CHROMA_COLLECTION` 改为目标名，重启服务。回滚时改回上一个集合并重启。本机已从 `rag` 切换到 `rag_v2`，旧集合保留。
- 上传支持 UTF-8 TXT，单文件最多 20 MiB，建议保留法名和独立条文标题。同名文件按新版本发布，失败可重试。重建只读 `data/*.txt`，请单独保留上传原文并在重建前放入该目录。
- 会话首次打开时从旧 JSON 导入 `chat_history/sessions.sqlite3`，保留原文件。数据库、旧会话和 `.env` 均为本地文件，不随新提交发布。

## 配置与接口

默认仅供单人本机使用。共享时在服务端设置独立令牌，参见 [.env.example](.env.example)。`API_AUTH_TOKEN` 对应管理员和旧会话，`API_USER_TOKENS` 中各用户的会话相互隔离、共享只读知识库。Vue 令牌仅留在当前页面，刷新后需重新输入。

| 后端接口 | 用法 |
| --- | --- |
| `GET /health` | 公开存活检查，不验证模型可用性 |
| `GET /sessions` | 按标题 `q` 搜索，`limit` 默认 30、最大 100，`offset` 分页，只返回摘要 |
| `/sessions/{id}` | GET 详情，PATCH 改标题，DELETE 删除，POST 到 `/pin` 子路径置顶 |
| `POST /chat` | 发送 `question`，续聊带 `session_id` 和 `expected_revision`，重生成再带 `regenerate_message_id` |
| `POST /upload` | 管理员用表单字段 `file` 上传 |

SSE 顺序为 `session → 正文增量 → sources → trace → done`。仅在完整回答和引用写入后发送 `done`。收到 `error`、版本冲突或意外断流时刷新会话核对。

根目录 [mcp_servers.json](mcp_servers.json) 默认启用搜索工具，设置 `MCP_SERVERS_JSON=[]` 可关闭默认工具。在线问答可能发送问题、必要历史、证据及工具查询到外部服务，避免输入敏感信息。引用只核对库内出处，法规时效和结论需另行核实。

## 离线复核

```bash
(cd backend && PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m unittest discover -s test -p 'test_*.py')
(cd backend && .venv/bin/python test/evaluate_retrieval.py)
(cd frontend && npm test && npm run build)
docker compose config -q
```

评测脚本默认以三份 TXT 检查条号定位和引用归属，不调用模型。显式加 `--online` 才在当前库对比向量、BM25、融合、精排和邻条覆盖，会发送开发问题和候选正文并产生费用。
