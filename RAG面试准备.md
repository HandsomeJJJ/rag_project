# 法律问答项目速记

[启动与回滚](README.md) · [通用面试题](大模型面试.md) · 2026-12-12

**一分钟介绍**　我把法律问答拆成找条文、组织回答、核对出处三步。指定法名和条号时优先定位原文，描述纠纷时并行做语义和关键词检索。模型生成时通过 SSE 逐块返回。后端只把能在本轮证据里唯一定位的条文标为引用，将回答和引用一起写入 SQLite。这样可以回看原始记录，也能查出哪一步出现偏差。

## 容易追问的五点

| 问题 | 实现与取舍 |
| --- | --- |
| 同一条号出现在多部法律中怎么办 | 按法名、条号和附加条号定位，结合本轮证据编号、来源版本与正文偏移复核。多版本或多分片无法消歧时标记待核实。补充库有来源、修订或通过日期和施行日期。核对来源后仍须判断适用时间。 |
| 自然语言问题怎么检索 | 多轮追问优先继承唯一法名和明确版本，多个诉求最多并行查三次。向量和单字＋双字 BM25 各取 20，用 RRF 融合，常数 60。按条补充短证据，精排最多取 6，再补原文关联和邻条。证据上限 4,000 字符。一条召回路径超时可用另一条，精排失败保留融合顺序。 |
| 重传文件为什么不会重复 | 按文件、规范法名、正文、切分参数和嵌入模型生成版本，用版本和块序号生成 ID。失败重试只补缺块，清单事务提交后切换可见版本。快照按有效版本和来源过滤条件失效。 |
| 如何保留长对话 | 完整正文与引用持久化。下一次构造上下文时，未摘要历史达到 5 轮就总结较早部分，默认留最近 3 轮，预算紧张可提前压缩。用消息序号记录进度，历史预算约 4,000 token。重生成只看原问题之前的历史，按消息 ID 和会话版本校验写回。 |
| 工具、停止和断流怎么处理 | MCP 异步发现工具，默认复用连接，最多 3 轮工具调用后由无工具模型收尾。Vue 把增量放在草稿里，收到 done 再回读。断开时关闭流，提交前检查断连。已经提交的请求可刷新确认，外部调用可能仍会计费。 |

## 验证过什么

- 三份 TXT 共 645 个主条号、172 块。本机新集合复用 169 个向量，补齐 3 个。中文和阿拉伯数字各 645 次直查与引用核对全部通过。18 条手工开发问题的 BM25 前六命中从 16 条提高到 18 条。
- 本机另同步 8 份官方资料，2,194 条直查、出处和全文校验通过。[开发集](backend/test/quality.md)在扩库后完整覆盖 131/135 个正例、226/230 个目标条号。合成开发题只衡量证据覆盖，未测最终回答准确率。
- 模拟 300 ms 慢检索，10 组并发请求中的健康检查和另一条快聊天均先完成。使用本地模型桩，未计入真实网络和推理延迟。
- Python 3.10 和 3.11 各通过 148 项测试，3.11 后端业务模块含分支的综合覆盖率 86%。500 个模拟会话下，翻页只查一次会话表，返回 30 条摘要。前端 31 项测试通过，浏览器实测了草稿恢复、停止生成、刷新引用和不同身份隔离。

<details>
<summary>展开 2026-10 旧版长笔记，仅供查阅演进过程。下文的代码行号、锁、接口和统计已过期。</summary>

# RAG 面试准备 · 项目全量实现手册

> 对象项目：法律智能问答助手（RAG + 混合召回 + Agent/MCP + 记忆压缩 + Vue3/FastAPI）
> 本文件只讲**这个项目里真实存在的东西**：功能、实现细节、参数、代码位置、边界与坑。
> 通用八股（RRF 公式、BM25 推导、Transformer、Docker 概念）在 `大模型面试.md`，两份互补，不重复。
> 文中所有数字为 2026-10-27 在本地仓库当场测得；测量与复跑命令见第 7 节。
>
> **🔇 口述总原则（先记这条）**：面试里只讲**做了什么、能证明什么**；没做的、已知缺陷、未修项**一律不主动说**。
> 第 4 节自查表、11.5「我还没做」、B 档缺口——这三处是**给我自己看的**，用来兜住口径不越线（不吹成"已验证/生产级"），不是台词。
> 被直接问"有什么不足/还想要做什么"时，用第 5 节的**下一步计划**答（谈未来、不谈缺陷），见 Q47。
>
> **⚠️ 2026-10-27 本轮已落地一批升级**（算法层精排/改写/邻条扩展、生成层真 token 流式与逐工具 schema、工程层 MCP 长驻连接与鉴权限流 trace）。
> **先读第 11 节**（每项的改动位置与实测前后数字）和**第 12 节**（端到端职责表 + 一次提问的 27 步调用顺序）、**第 13 节**（82 组追问库，按请求链路分八章：前端 → 交互 → 后端接收 → 编排 → 算法 → 分块入库 → 存储 → 口径）。本文件其余小节里凡与这些节冲突的描述，都以这两节为准（旧描述我在对应处标了「已升级」）。

---

## 0. 30 秒电梯稿（先背这个）

我做的是一个面向劳动法/教育法场景的**本地 RAG 问答系统**，全栈自己写：
后端 FastAPI + LangChain，前端 Vue3，Docker Compose 部署。

链路是四段：

1. **入库**：法律 TXT 先做噪声预处理（切目录、去重复法名），再按"条"为最小单位做结构化解析，按"编/章/节"分组贪心合并成 ≤600 字的 chunk（超长条再按款/项二级切分），带 11 个法律层级元数据写入 Chroma；MD5 全文去重，DashScope embedding 有单批 10 条上限所以分批写。
2. **检索**：向量 top20 与 BM25 top20（字符级分词，索引常驻内存、按**内容指纹**失效）**依次召回后**用 RRF(k=60) 融合出 20 条候选，再过 `gte-rerank-v2` 精排出 top6、按条号做同章节邻条扩展，带元数据拼进 system prompt。
3. **生成**：qwen3.8-max 做主模型，走 DashScope 的 OpenAI 兼容端点做 **token 级流式**；MCP 工具按"逐工具真实 JSON Schema"绑定（不再是单个元工具），模型自己决定"本地证据够不够、要不要联网"，最多 3 轮工具循环后强制收敛；答案生成后再从文本里对齐出被引用的条号，作为 `sources` 事件回给前端。
4. **记忆**：会话历史落本地 JSON（原子写 + `.lock` 互斥），每次写入前跑三层压缩——按用户发言切轮次、保留最近 3 轮、超过 5 轮把旧轮交给轻量模型做增量摘要、最后按 4000 token 预算裁剪最旧轮。摘要对模型可见、对 UI 不可见。

前端是完整聊天产品：SSE 流式、停止生成、复制原文、重新生成指定回答、会话搜索/重命名/置顶/删除、TXT 知识文件上传。

---

## 1. 项目全景

### 1.1 技术栈（真实依赖，非愿望清单）

| 层 | 选型 | 关键点 |
|---|---|---|
| 主模型 | `qwen3.8-max`（env `CHAT_MODEL_NAME`） | 生成最终法律回答。**原硬编码的 `qwen3-max` 在本账号实测 404 "Model not exist"** |
| 轻量模型 | `qwen3.8-flash`（env `LIGHT_MODEL_NAME`） | 记忆摘要与查询改写。原 `qwen-turbo` 同样不在账号模型列表内 |
| 向量模型 | `text-embedding-v4` | 单批上限 10 条 → 触发分批写入设计 |
| 模型接入 | DashScope compatible-mode + `langchain_community.ChatTongyi` | 优先 `init_chat_model(..., model_provider="tongyi")`，异常回退 `ChatTongyi` |
| 框架 | `langchain>=1.0` / `langchain-core>=1.0` / `langchain-text-splitters` / `langchain-chroma` / `langchain-community>=0.4` | 已是 LangChain v1 语法 + v0 社区包混用，代码里对两版都做了兼容 |
| 向量库 | `chromadb>=1.3.5` 本地持久化 | 单 collection `rag`，`PersistentClient` 目录 `chroma_db/` |
| 关键词检索 | `rank-bm25`（`langchain_community.retrievers.BM25Retriever`） | 自建字符级 tokenize，不引 jieba |
| Agent 协议 | `mcp>=1.0`，stdio | 客户端 + 一个本地 FastMCP Server |
| API | `fastapi>=0.115` + `uvicorn[standard]` + SSE | `StreamingResponse`，`text/event-stream` |
| 前端 | Vue 3.5 + Vite 6 + `marked` 15 + `dompurify` 3 | 单文件组件 `App.vue`，无路由、无 Pinia |
| 部署 | Docker Compose 两容器（后端 + 前端 Nginx） | 数据目录全部 bind mount |
| 遗留 UI | Streamlit 1.35–1.40 | 保留为算法调试页 |

### 1.2 全链路时序（一次提问实际发生了什么）

```
Vue App.vue ──POST /chat {question, session_id}──▶ api/main.py
                                                     │
                                        校验 session_id 正则（防路径穿越）
                                                     │
                                     lifespan 里单例 RagService（进程级）
                                                     │
                     chain.astream()  ← RunnableWithMessageHistory（包 async 生成器链）
                                                     │
                        同一个事件循环逐块产出，不再起工作线程、不再切片
                                                     │
              ┌──────────────── hybrid_retriever.retrieve(question) ────────────────┐
              │  Chroma similarity_search top20            BM25 top20（内存索引）    │
              │        └── _doc_key 去重 + RRF 1/(60+rank) → 候选 20 ──┘             │
              │              → gte-rerank-v2 精排 top6 → 同章节邻条扩展              │
              └───────────────────────────────┬──────────────────────────────────────┘
                                              ▼
                     system prompt = 角色 + 输出结构 + 规则 + 证据 + MCP 工具目录
                                              ▼
                        qwen3.8-max.bind_tools([逐工具 schema])  ← 最多 3 轮
                                              │  有 tool_calls
                                              ├────────▶ MCPConnectionPool（长驻 stdio 会话）
                                              │            → run_coroutine_threadsafe / wrap_future
                                              │            → ToolMessage 回填 messages
                                              │  无 tool_calls
                                              ▼            ▼
                                        最终文本 ◀──── 3 轮用尽后强制再 invoke 一次收敛
                                              ▼
              FileChatMessageHistory.add_messages → _compress_messages → 加锁 + 原子写 JSON
                                              ▼
        链（async 生成器）逐块产出 → 同一事件循环直接 astream 转发为 SSE content 帧
                                              ▼
        extract_citations(答案, 证据) → event:sources 引用溯源 → event:trace 链路指标
                                              ▼
        前端 ReadableStream 手解 SSE：event:session / data:content / event:sources / event:trace / event:error / event:done
```

### 1.3 模块与代码位置总表

| 模块 | 文件 | 核心函数/类 | 行数 |
|---|---|---|---|
| 配置 | `backend/core/config.py` | 模块级常量（本轮新增精排/改写/模型/thinking/鉴权/限流/trace 开关） | 120 |
| 模型工厂 | `backend/core/llm_factory.py` | **本轮新增**：`build_chat_model`，ChatOpenAI(compatible-mode) → init_chat_model → ChatTongyi 三级回退 | 82 |
| 预处理 | `backend/ingestion/legal_preprocess.py` | `preprocess_legal_text` | 105 |
| 分块 | `backend/ingestion/legal_chunker.py` | `parse_legal_article_units` / `build_chunks_from_article_units` / **`split_long_article`（新增）** | 313 |
| 入库 | `backend/ingestion/ingest_service.py` | `KnowledgeBaseService.upload_by_str` / `add_texts_in_batches` / `check_md5` | 100 |
| 向量层 | `backend/infra/vector_store.py` | `VectorStoreService.get_vector_docs` / `get_all_documents` | 37 |
| 混合召回 | `backend/retrieval/hybrid_retriever.py` | `HybridRetrieverService.retrieve` / `rrf_fuse` / **`_corpus_fingerprint`（新增）** | 143 |
| 精排 | `backend/retrieval/reranker.py` | **本轮新增**：`rerank_documents`（DashScope gte-rerank-v2）/ `build_rerank_fn` | 141 |
| 邻条扩展 | `backend/retrieval/neighbor_expansion.py` | **本轮新增**：`cn_number_to_int` / `expand_with_neighbors` | 146 |
| 引用溯源 | `backend/generation/citations.py` | **本轮新增**：`extract_citations` / `cited_articles` | 86 |
| 生成/Agent | `backend/generation/rag_service.py` | `RagService._run_agent_stream`（async 生成器）/ `_build_chain` / `stream_sync` / `_rewrite_query` | 433 |
| MCP 客户端 | `backend/agent/mcp_client.py` | `MCPClientManager` / **`MCPServerConnection` + `MCPConnectionPool`（长驻，新增）** / `_resolve_python_command` | 587 |
| 工具桥接 | `backend/agent/tool_executor.py` | `MCPToolExecutor`(+`aexecute`) / **`build_mcp_tools` + `MCPToolRegistry` + `_build_args_schema`（新增）** / `build_mcp_tool`（兜底） | 138 |
| MCP Server | `backend/servers/web_search_mcp.py` | `web_search`（FastMCP tool，超时降到 8 s） | 68 |
| 记忆 | `backend/memory/history_store.py` | `_compress_messages` / `FileChatMessageHistory` / **`_atomic_write`（新增）** / 会话元数据 CRUD | 503 |
| API | `backend/api/main.py` | `lifespan` / `/chat`（真流式 + sources + trace）/ `/sessions` / `/upload` / **`require_token` + `TokenBucket`（新增）** | 345 |
| 前端 | `frontend/src/App.vue` `frontend/src/style.css` | `streamQuestion` / `regenerate` / `renderMarkdown` | 566 + 706 |
| 遗留 Demo | `backend/app/streamlit_chat.py` `streamlit_upload.py` | `_consume_query_action` / `load_messages_from_history` / **`stream_sync` 调用（本轮改）** | 966 + 39 |
| 测试 | `backend/test/` | 8 个 unittest 文件（63 例）+ `echo_mcp_server.py` 夹具 + 2 个调试脚本 | 1,048（测试）+ 160（夹具与脚本） |

### 1.4 关键数字速查（全部当场实测）

| 指标 | 值 | 怎么得到 |
|---|---|---|
| Chroma `rag` collection 向量数 | **现存 170**（`刑法.txt` 128 / `paper.txt` 21 / `Edu_Law.txt` 21）。注意：分块升级后重新入库会变成 **172**（刑法 130），但当前库里的向量仍是旧切分产物——MD5 去重会挡住重复上传，重建要先清 `md5.text` | `chromadb.PersistentClient(...).get_collection('rag').count()` |
| 其中来源分布 | `刑法.txt` 128 / `paper.txt` 21 / `Edu_Law.txt` 21 | 同上，读 metadata |
| 刑法原始文件 | 59,859 字 → 清洗后 58,101 字 → **452 个"条"单元 → 130 个 chunk**（升级前 128） | 复跑第 7 节脚本 |
| chunk 长度分布 | 重新切分后：130 chunk、**均长 441 字、最长 600 字、超上限数 0**（升级前 128 chunk、均长 448、最长 825、1 个超限） | 超长条现在按"款/项"二级切分，见 2.3 与第 11 节 |
| 元数据字段 | **11 个**（9 个层级字段 + `article_piece` / `article_piece_total`） | 用当前分块器实切一遍数 metadata 键（第 7 节命令 3 的最后一项 `len(m[0])`）。**注意：库里现存的 170 条仍是旧切分的 9 字段**，重灌才带 11 字段 |
| 结构覆盖 | 15 章 / 37 节；part/chapter/article 缺失率 **0%** | 同上 |
| 劳动法 / 教育法 | 107 单元→21 chunk（13 章）；86 单元→21 chunk（10 章）。**两者 part 缺失 21/21**，因为这两部法只有"章"没有"编"——不是 bug，但说明 `test_step1_metadata.py` 里"缺失率 ≤5%"的断言是按刑法测的，换法不能直接套用 | 同上 + `test_step1_metadata.py` |
| 代码总量 | **6,840 行**：Python 5,563（38 个文件；源码 4,355 + 测试 1,208）+ 前端 1,277（`App.vue` 566、`style.css` 706、`main.js` 5） | `wc -l`，不含 venv/node_modules/lock/markdown |
| 单测 | **63 个用例，约 1.1s 全绿**（升级前 14 个）：memory 6 / metadata 6 / batching 2 / agent 流式 4 / API 8 / 检索增强 15 / 切分与存储 9 / MCP 与 schema 13 | `python -m unittest discover -s test` |
| 流式实测（升级后） | 一次真实 `/chat`：**311 个内容帧**，首帧内容 **1523 ms**，总 15.8 s | live curl 实测 |
| 流式对照（同一模型 qwen-max） | 旧 `ChatTongyi.astream`：**1 个块 / TTFT 1164 ms**；新 `ChatOpenAI`：**13 个块 / TTFT 378 ms** | 见第 11 节 |
| thinking 开关代价 | qwen3.8-max：思考开 → 首内容 **10427 ms**；思考关 → **808 ms**（默认关） | 直连 compatible-mode 实测 |
| MCP 长驻对照 | 单次工具调用中位数：长驻 **1.9 ms** vs 旧的按调用新建 **284.8 ms**；长驻启动一次性 554 ms | echo server 实测 6+6 次取中位数 |
| 精排可用性 | `gte-rerank-v2` 200、`qwen3.7-text-rerank` 200、`gte-rerank` 403（默认用前者） | 直连原生 rerank 端点实测 |
| 召回参数 | vector_k=20, bm25_k=20, final_k=6, rrf_k=60，精排候选 `rerank_candidate_k`=20，扩展后证据上限 4000 字 | `core/config.py:35-51` |
| 分块参数 | max_chars=`chunk_size`=600，overlap_articles=0 | `core/config.py:19-21` |
| 记忆参数 | keep 3 轮 / trigger 5 轮 / 预算 4000 token / 摘要 ≤1500 字 | `core/config.py:77-81` |
| token 估算 | `max(1, len(content)//2) + 6` | `memory/history_store.py:64-78` |
| Agent 循环上限 | 3 轮，用尽后再强制调用一次 | `generation/rag_service.py:363-369` |
| SSE 帧粒度 | 模型增量块直接成帧（旧版为服务端 32 字切片，**本轮已废弃**） | `api/main.py:261-273` |
| 会话标题长度 | 首次提问前 28 字 | `api/main.py:280` |

---

## 2. 逐模块实现细节

### 2.1 配置层 `core/config.py`

**做了什么**：单一配置文件模块（不是 dataclass、不是 pydantic Settings），用 `Path(__file__).resolve().parents[2]` 反推项目根，`load_dotenv(PROJECT_ROOT/".env")`，之后所有路径都基于项目根拼。

**为什么这么定位根目录**：程序可能从 `backend/` 启动（`uvicorn api.main:app`），也可能从仓库根启动，还可能被 Streamlit 拉起。用 `parents[2]` 而不是 `os.getcwd()`，保证 `data/`、`chroma_db/`、`chat_history/`、`md5.text` 在任何 CWD 下都指向同一份。Docker 里再由 `PYTHONPATH=/workspace/backend` 配合。

**可答细节**：
- 分块 separators（`core/config.py:22-28`）是给 `RecursiveCharacterTextSplitter` 准备的，**当前主链路已不用**——见 2.3。同理 `chunk_overlap=150`、`max_spliter_char_number`、`similarity_threshold`、`retrieval_top_k=5`（只服务于未被调用的 `VectorStoreService.get_retriever()`）都是历史遗留键。
- 面试讲法：「我从固定分隔符递归切分演进到按法条结构切分，旧配置键我保留了但标注为兼容路径，新路径只依赖 `chunk_size` 当 max_chars。」这是可以主动展示的演进，不是脏代码致命伤。

**深挖点**：`build_session_config` 返回 `{"configurable": {"session_id": ...}}`，这是 `RunnableWithMessageHistory` 把 session_id 传给 `get_history` 的唯一通道。

### 2.2 法律文本预处理 `ingestion/legal_preprocess.py`

**做了什么**（`legal_preprocess.py:21-95`，三步）：

1. **切头部噪声**：先 `\r\n→\n` 归一，再找第一个 `\n第X编`，没有就退到第一个 `\n第X条`，把位置之前的所有内容（书名、目录、通过/修正日期、起草说明）**整体丢弃**。理由：这些段落对检索是纯噪声，会被切成没有法条语义的 chunk。
2. **行级黑名单**：编译 `^目\s*录\s*$`、`^中华人民共和国刑法\s*$`、`^\（.*?\）$` 三个模式，逐行 strip、丢空行、丢命中行。
3. **目录区块反污染**（`legal_preprocess.py:59-91`，这段是最容易被追问的）：遍历行，在**遇到第一条法条之前**只更新 `pre_context{part,chapter,section}` 而不输出；一旦命中 `LINE_ARTICLE_PATTERN`，把当下这组编/章/节作为正文真正的起点补回输出，之后原样保留所有行。效果：目录里那些"第一章 总则 …… 第五条"的行被丢弃，但正文首个法条的层级上下文被补回，不会让前面的 chunk 变成"无家可归"的条文。
4. 最后 `re.sub(r"\n{2,}", "\n", ...)` 压空行。

**关键正则设计**（`legal_preprocess.py:11-15`）：`LINE_ARTICLE_PATTERN` 要求条号后**必须跟空白**（`[\s　]`，含全角空格），这是为了避免把正文里"根据第十条规定"这类引用误判成新条标题。`INLINE_ARTICLE_BREAK_PATTERN` 用负向后视 `(?<!\n)` + 前向预查，专门处理没有换行、连排成一坨的法条，`legal_chunker.py:34` 会把它们强行断行。

**实测**：刑法 59,859 → 58,101 字（约 3% 是纯噪声），单元数 452。

**边界（🔇 自用，被问才答）**：
- 噪声黑名单里硬编码了"中华人民共和国刑法"，换法典需要扩列表或改通用规则（可改成"丢弃首个法条前的重复书名行"）。
- 中文数字模式覆盖 `一二三四五六七八九十百千零〇0-9`，够用于现行法典编号；阿拉伯数字混排也能吃。
- 全角空格 `\u3000` 是实际数据里的分隔符（元数据里 `第一编　总　则` 中间就是它），不加进字符类会全部漏识别。

### 2.3 结构化分块 `ingestion/legal_chunker.py`

**这是项目里最值得讲的一块，"领域知识驱动 chunking" 的落点。**

**第一步 `parse_legal_article_units`（`legal_chunker.py:31-92`）**：按行状态机扫描，把正文解析成 `{part, chapter, section, article_no, text}` 的"条单元"列表。
- 遇 `编` → 更新 state.part 并清空 chapter/section；遇 `章` → 更新 chapter 清空 section；遇 `节` → 更新 section。**层级继承**保证每条法条都带着它所属的完整三级路径。
- 遇新的"第X条"行 → `flush_current()` 收尾上一条，开新单元；条号后同行有正文就一起进 `lines`，没有就只放条号，后续行继续 append。
- 空行丢弃；`Article` 之前的散行（`current is None`）直接忽略，即"没有条号归属的文字不入库"。

**第二步 `build_chunks_from_article_units`（`legal_chunker.py:95-166`）**：
- 先算 `chapter_end_map`：每个 chapter 出现过的最后条号 → 用于元数据 `article_end`（该章真实末条）。
- 按 `(chapter, section)` 分组，`scoped_order` 保留原顺序 → **chunk 严格不跨章、不跨节**。法律问答里跨章拼接会引入错误关联（比如把"刑罚种类"和"死刑"混在一个 chunk），这是我认为必须守住的约束。
- 组内双指针贪心合并：累计长度接近 `max_chars=600` 就收；`if end == start: end = start + 1`（`legal_chunker.py:194`）是**兜底**——单条法条本身超 600 字时不能空转。**已升级**：过去这里会产出一个 825 字的整块，现在由 `split_long_article`（`legal_chunker.py:23`）做**款/项二级切分**：优先按行首的 `（一）（二）`、`(1)`、`1.` 标记切，没有标记退到句号边界，两者都没有才按上限硬切。实测刑法 128 → **130 chunk，最大 600 字、超限数 0**，第四百五十二条变成 3 片。
- `overlap_articles=0`（配置默认）：`next_i = end - overlap_articles`，且 `next_i > start` 否则退回 `start+1`，保证不死循环。**故意不做重叠**：条与条之间语义独立，重叠会把同一条复制进两个 chunk，污染 BM25 词频和 RRF 去重。想讲成设计决策而不是遗漏。
- 元数据 **11 字段**（实测 collection metadata）：`source/create_time/operator/part/chapter/section/article_no/article_end/chunk_article_end` + 新增 `article_piece`/`article_piece_total`。`article_no`=本 chunk 首条，`chunk_article_end`=本 chunk 末条，`article_end`=所属章末条；分片序号保证一条被切开时**每片仍标同一条号**，引用对齐与邻条扩展都不会错位。首末条组合能在 prompt 里告诉模型"我给你的这段是第X条到第Y条，该章一直到第Z条"。

**遗留路径**：`extract_chapter_article_end_map`、`build_legal_chunk_metadata`（`legal_chunker.py:169-240`）是早期"先切字符串再回填元数据"的实现，现在只在 `__all__` 里保留，主链路走 units 路径。`test_step1_metadata.py` 里有专门用例锁住"chunk 不跨章"和"第一章末条应为第十二条"。

**面试话术**：「固定 500 token 切法条会把'有下列情形之一的…(一)(二)(三)'切成两半，检索回来的是残缺构成要件。我改成以'条'为原子单位、在章/节作用域内贪心合并，并用单测锁住不跨章。」

### 2.4 入库服务 `ingestion/ingest_service.py`

**主流程 `upload_by_str`（`ingest_service.py:64-91`）**：
`preprocess_legal_text` → MD5 → 命中则返回 `[Repeat]` → `parse_legal_article_units` → `build_chunks_from_article_units` → 无 chunk 返回 `[Warn]` → 回填 `metadata["source"]=filename` → 分批写 Chroma → `save_md5` 追加 → 返回 `[Success]`。

**三个实现细节值得说**：
1. **MD5 是对"清洗后"文本算的**，不是原始文件字节。好处：同一部法换个来源、多处空行/目录差异，清洗后归一，仍能识别为重复；代价：改动黑名单会让旧哈希失配。文件是 `md5.text`（仓库根），一行一个哈希，当前 2 条。
2. **`add_texts_in_batches(batch_size=10)`**（`ingest_service.py:12-22`）：`DashScopeEmbeddings` 单次 `embed_texts` 有 10 条上限，超了直接报错。`Chroma.add_texts` 内部会调 embedding，所以必须在写入侧分批。`texts/metadatas` 长度不等主动 `raise ValueError`。128 个 chunk 就是 13 次批量写。
3. `KnowledgeBaseService.__init__` 里 `os.makedirs(persist_directory, exist_ok=True)`，空库首次启动不炸。

**边界**：MD5 文件是线性扫描比对，量级到万级需要换 set/sqlite；重复内容没有 force-reindex 参数（当前只能先手删 `md5.text` 行）。

### 2.5 向量层 `infra/vector_store.py`

- `get_vector_docs(query, top_k)`（`vector_store.py:22-27`）：每次调用现取一个 `as_retriever`，走 Chroma 默认余弦相似度（`space: cosine`）。`retrieval_source_filter` 非空时加 `{"source": ...}` where-filter，可做"只在劳动法范围内检索"的库级路由。
- `get_all_documents()`（`vector_store.py:29-37`）：直接读 `vector_store._collection.get(include=["documents","metadatas"])` 把全库文档拉出来给 BM25 建索引。
- 🔇 **自用**：这行访问了 Chroma 私有属性（代码里带 `# noqa: SLF001`），170 条规模没问题；库到万级要改成 `get(limit/offset)` 分页 + 增量索引。**不主动提**，但如果面试官读到 `vector_store.py:29`，我要能接住这句。
- `get_retriever()` 属于遗留路径，`RagService` 不调它（它用 `get_vector_docs`），别在简历里写"用 LangChain Retriever"。

### 2.6 混合召回 `retrieval/hybrid_retriever.py`

**`retrieve`（`hybrid_retriever.py:80-91`）**：向量 top20 → 确保 BM25 索引就绪 → BM25 top20 → 两路全空则返回 `[]` → `rrf_fuse([v, b], top_k=6, rrf_k=60)`。

**BM25 分词 `_char_tokenize`（`hybrid_retriever.py:10-12`）**：`[c for c in text if not c.isspace()]`，纯字符级，过滤空白。
- 为什么不用 jieba：不引额外依赖、对法律文本不怕分词歧义（"故意杀人"切错就丢了召回），字符 bi-gram/unigram 对中文关键词召回够稳；代价是词表膨胀、`k1/b` 语义变弱。这是个"够用且可控"的取舍，可以正面讲。

**BM25 索引生命周期 `_ensure_bm25`（`hybrid_retriever.py:90-108`）**：`BM25Retriever.from_documents(all_docs, preprocess_func=_char_tokenize)` 每次重建都是全量拉库 + 建索引，开销不小，所以我做失效判断：**条数没变就复用缓存，变了才重建**；库为空时置 `None`。**本轮把判据从「只看条数」升级成内容指纹**（`_corpus_fingerprint`，见 2.6.3）。
- **原弱点（本轮已修）**：过去只比条数、不看内容，「删一条 + 加一条」总条数不变就会读到旧索引。现在判据换成 `_corpus_fingerprint`（`hybrid_retriever.py:50-61`）= 条数 + 内容总字数 + 最新 create_time + 首尾文档键，单测里「同条数改内容则索引重建」是直接断言。改进方向：`count + 最新 create_time` 或 collection 版本号。

**`_doc_key`（`hybrid_retriever.py:15-25`）**：`source|chapter|article_no|chunk_article_end|hash(page_content[:120])`。
- 前 4 段是**语义键**，让同一条文在两路里能对上（向量分数与 BM25 分数必须落在同一个 doc 上才能相加排名）；尾部 `hash(...)` 兜住"元数据相同但内容不同"的分块。
- **坑**：用的是 Python 内建 `hash()`，字符串哈希默认带 `PYTHONHASHSEED` 随机化 → **跨进程不稳定**。因为融合发生在**同一次请求的同一进程内**，功能是对的，但不能拿这个 key 落盘或做缓存键。改进：`hashlib.md5(page_content[:120].encode())`。

**`rrf_fuse`（`hybrid_retriever.py:28-47`）**：`score(d) = Σ 1/(rrf_k + rank)`，rank 从 1 起，按分数降序切 `top_k`。
- 为什么 RRF 而不是加权分数：向量返回余弦距离（0~2 且越小越近/取决于实现），BM25 返回无上界的词频分数，量纲不可比；归一化再加权需要调 α，RRF 只看名次，天然免调参，`rrf_k=60` 抑制单路第 1 名的绝对优势。
- 参数口径：20+20 → 6。若某路为空，另一路照常融合（`if not vector_docs and not bm25_docs: return []` 只在两路全空时短路）。
- **已升级（2026-10-27）**：精排与查询改写都已落地，见第 11 节。当前 `retrieve` 的形状是 **双路召回 → RRF 出 20 → cross-encoder 精排出 6 → 邻条扩展**；开关与降级路径见 2.6.1/2.6.2。仍然没做的是 MMR 多样性与 HyDE，也**仍然没有 Recall@K/nDCG 基线**——加精排的代价是多一次模型调用，而我目前只能证明它"在跑"，不能证明它"更好"。

#### 2.6.1 cross-encoder 精排（本轮新增）

`retrieval/reranker.py`，在 RRF 之后再排一次：`retrieve` 先把候选池放宽到 `rerank_candidate_k=20`，再用 DashScope `gte-rerank-v2` 精排出 `final_k=6`（`retrieve` `hybrid_retriever.py:115-141`，精排调用在 `:128-136`）。

实现上的几个决定：
- **走原生 rerank 端点而不是 compatible-mode**：`.env` 里的 base_url 是 OpenAI 兼容地址，rerank 不在该协议里。`rerank_endpoint()`（`reranker.py:23`）从 `DASHSCOPE_BASE_URL` 取 scheme+host 再拼原生路径，也允许 `DASHSCOPE_RERANK_URL` 直接覆盖。
- **实测过模型可用性**：`gte-rerank-v2` 与 `qwen3.7-text-rerank` 返回 200，`gte-rerank` 是 403 AccessDenied。默认取前者，`RERANK_MODEL` 可覆盖。
- **返回体两种拼法都吃**：`output.results` 与顶层 `results`（`_parse_results`），并且**API 少返回的下标补在尾部**——精排服务漏一条就等于静默丢证据，宁可让它排在最后也不能丢。
- **任何失败都退回 RRF 顺序**：无密钥、超时、HTTP 错误、结构不认识，全部 `return candidates[:top_n]` 并打一行 `[RERANK]` 日志。精排是增强项，不能变成单点故障。
- **打分写回 metadata**：`rerank_score` 随证据进 prompt，我能在答案异常时回看"是不是精排把无关条文排上来了"。
- 命中证据后 chunk 上会带 `rerank_score`，`_format_document` 把它一起渲染。

#### 2.6.2 邻条/同节扩展（本轮新增，法律场景专属）

`retrieval/neighbor_expansion.py`，挂在 `hybrid_retriever.py:137`。做法是：命中的 chunk 用分块期就写好的 `article_no`/`chunk_article_end` 定位自己在 **(同一 source + 同一章 + 同一节)** 里的位置，再按条号顺序取前后各 `neighbor_articles_per_side=1` 个 chunk 补进来。

- 条号是中文数字，所以有 `cn_number_to_int`（"第二百十三条"→213）；解析不出来就不参与排序，绝不乱插。
- **总字符预算 `evidence_max_chars=4000`**：预算从命中块的总字数起算，逐个邻居累加；**装不下的那个邻居跳过**，不是整体中止——扩展是「能补几个补几个」。
- 补进来的 chunk 打 `expanded=True`，`_format_document` 会标注"（相邻条文自动补齐）"，前端引用条上也能看出来。
- 实测这条问题：一次真实提问里 RRF+精排出 6 条，扩展后 **9 条证据（+3）**，答案里出现"第二十五条/第二十八条/第九十八条…"等可核对条号。
- 严格不跨节是刻意的：跨节扩展等于把别的法律段落塞进同一段证据，比不扩更糟。

#### 2.6.3 BM25 索引失效改成内容指纹（本轮修复）

原来只看条数（旧 A4）。现在 `_ensure_bm25`（`hybrid_retriever.py:90`）比较 `_corpus_fingerprint`（`hybrid_retriever.py:50`）= **条数 : 内容总字数 : 最新 create_time : 首尾文档键尾部**。删一条加一条、内容改了条数没变，指纹都会变，索引就重建。单测里"同条数改内容 → 指纹变化且索引重建"是直接断言这一点的。

### 2.7 生成与 Agent `generation/rag_service.py`

**装配（`rag_service.py:30-47`）**：`VectorStoreService(DashScopeEmbeddings(text-embedding-v4))` + `HybridRetrieverService`（注入两个 callable，而不是让它自己 import，便于单测替换）+ `MCPClientManager.from_environment()` + `MCPToolExecutor` + `chat_model` + `tool_model` + `chain`。全进程只在 FastAPI `lifespan` 里构造一次。

**链结构（`rag_service.py:49-62`）**：
`RunnableLambda(invoke_agent)` 包 `self._run_agent(question, history)`，外面套 `RunnableWithMessageHistory(chain, get_history, input_messages_key="input", history_messages_key="history")`。
- `history_messages_key="history"` 意味着历史以 kwargs 传进我的 lambda，**不是** LangChain 自动拼进 prompt 的形式；好处是我能完全掌控消息数组顺序（System → history → Human），坏处是 `RunnableWithMessageHistory` 自带的输入裁剪用不上，压缩全在我自己的 `history_store` 里做。
- **已升级（本轮最重要的改动）**：链内部改成 **async 生成器**（`_build_chain`，`rag_service.py:93`），`chain.astream()` 直接产出真实增量。两个必须知道的实现事实：
  1. 我用探针实测过 LangChain 1.4 的语义：`RunnableLambda` 包 async 生成器后，`.astream()` 会逐块产出且 `RunnableWithMessageHistory` 仍把**拼接后的全文**写入历史；但**同步 `.stream()` 会直接抛 `Cannot stream a coroutine function synchronously`**。
  2. 因此 Streamlit Demo 不能再用 `chain.stream()`，我加了 `stream_sync()`（`rag_service.py:112`）：独立线程 + 独立事件循环驱动 `astream`，用队列把增量交回同步调用方。
  3. **旧结论已作废**：`ChatTongyi.astream` 实测只有 1 个块（它内部退化成 `ainvoke`），所以真流式必须走 OpenAI 兼容端点的 `ChatOpenAI`。同一模型 qwen-max 的对照：**1 块/TTFT 1164ms → 13 块/TTFT 378ms**。

**工具绑定与优雅降级（`rag_service.py:64-75`）**：`mcp_executor.has_tools()` 为假直接返回裸 `chat_model`；为真才 `bind_tools([build_mcp_tool(...)])`，且整个绑定包在 `try/except` 里，绑不上就退回裸模型。`_run_agent` 里再按 `has_tools()` 现场选 `self.tool_model` / `self.chat_model`。

**System Prompt（`rag_service.py:94-111`）五段式**：
1. 角色：「拥有多年实务经验的**劳动法与教育法专业助手**，可在需要时调用外部 MCP 工具」。
2. 输出结构（写死 4 个带 emoji 的小节）：`### ⚖️ 初步判定` / `### 🔍 深度分析` / `### ⚠️ 风险预警与待核实点` / `### 📜 免责声明`。前端 markdown 渲染正好吃这套。
3. 规则 **6 条**：优先本地证据、引用本地条文必须写具体条号（例「第X条」）、工具调用最小化、无工具时诚实说明、**严格禁止编造法条/数据/查询结果**、保持专业与同理心。
4. `【本地检索证据】` + `_format_document(docs)`。
5. `【可用外部 MCP 工具】` + 工具目录文本（名称、描述、JSON Schema 入参）。

**`_format_document`（`rag_service.py:185-203`）**：每条证据 `[{i}] source=… chapter=… article=…` + `原文片段：…`；空结果输出 `"无相关参考资料"`——**故意不给空串**，空串会让模型自由发挥，明确告知"没有证据"是抑制幻觉的低成本手段。

**Agent 循环（`rag_service.py:168-221`，这是被问最多的地方）**：
```
messages = [System(证据+工具目录)] + history + [Human(question)]
for round_idx in range(3):
    response = model.invoke(messages)
    tool_calls = _parse_tool_call(response)
    if not tool_calls: return _extract_text(response)
    messages.append(response)
    for call in tool_calls:                     # 一轮多个调用：逐个 await（顺序执行，不是并发）
        result = mcp_executor.execute(server_name, tool_name or call.name, arguments)
        messages.append(ToolMessage(result, tool_call_id=call_id))
return _extract_text(model.invoke(messages))    # 3 轮用尽后强制收敛一次
```
- 判定它是**基于 function-calling 的工具循环**，不是标准 ReAct（没有 `Thought:` / `Observation:` 文本轨迹），也不是 LangGraph 状态机。简历/口述要精确到这个措辞。
- **循环上限 3 + 兜底 invoke** 就是"防无限调用"的实现：既限制工具次数，又保证一定有面向用户的文本输出（最后一轮即便模型仍想调工具，我也只取它的文本）。
- 工具异常**不抛出**：`except Exception: result_text = f"MCP 工具调用失败: {exc}"`，作为 ToolMessage 回喂给模型 → 模型可以改写答案或诚实说明。这是"工具失败降级为观测"而不是"失败中断会话"。
- **兼容性硬编码**（都是真实踩坑）：
  - `_parse_tool_call`（`rag_service.py:254-266`）同时吃 dict 形式和对象形式的 tool_call，`id` 兼容 `id` / `tool_call_id`。
  - `_normalize_tool_args`（`rag_service.py:293-305`）：模型有时给 dict，有时给 JSON 字符串；解析失败就包成 `{"value": raw}` 保证下游不炸。
  - `_extract_text`（`rag_service.py:278-291`）：content 可能是 str，也可能是 `[{"text": ...}]` 块列表。
  - `_tool_message_from_result`（`rag_service.py:268-276`）：缺 `call_id` 时补默认 `"mcp_call"`，否则部分 provider 会报 ToolMessage 无 id。
- `_print_debug_block`（`rag_service.py:39-46`）打印每轮 Agent 输出，是本地调试工具循环的主要手段。

**模型初始化（本轮重构为 `core/llm_factory.py`）**：以前 `_build_chat_model`（rag_service）与 `_build_light_model`（history_store）各写一份 `init_chat_model` + `ChatTongyi` 回退，容易漂移；现在统一走 `build_chat_model(name)`，优先级是 **`ChatOpenAI`(compatible-mode，唯一能 token 流式的路径) → `init_chat_model(tongyi)` → `ChatTongyi`**，并显式设 `temperature=0.2`（修掉旧 A9：以前完全没设，走 provider 默认）。

**本轮新增的四处生成层改动**：

1. **模型名改成环境变量可覆盖，且默认值换成本账号真实存在的型号**。实测原硬编码的 `qwen3-max` 与 `qwen-turbo` 在 compatible-mode 和原生端点上都返回 **404 "Model not exist"**（`GET /models` 的 182 个模型里也没有），`qwen-max`/`qwen3.8-max` 才可用。所以 `CHAT_MODEL_NAME` 默认 `qwen3.8-max`、`LIGHT_MODEL_NAME` 默认 `qwen3.8-flash`。**这是一个此前没被发现的真 bug**：旧代码走到 `ChatTongyi` 回退分支，而那条路本身也报同一个 404。
2. **thinking 开关**：`qwen3.8-max` 默认是思考模型，实测思考开时**首内容 10427 ms**、关时 **808 ms**。对话式问答要响应感，所以默认 `enable_thinking=False`（`CHAT_ENABLE_THINKING=1` 可打开），通过 `extra_body` 透传给 compatible-mode。
3. **查询改写**（`_rewrite_query`，`rag_service.py:225`）：历史消息 ≥ `query_rewrite_min_history_messages=2` 时，先用轻量模型把"那第二种情形呢"改写成可独立检索的问题，**改写只用于检索，进 prompt 的仍是用户原话**。异常/超时/超长（>120 字）一律回退原问题，有单测锁住"模型挂了检索不能中断"。代价是多一次小模型调用。
4. **逐工具 schema 绑定**（`agent/tool_executor.py`）：把 MCP 的 `input_schema` 动态转成 pydantic 模型（`create_model` + 类型映射 + required），每个工具一个 `StructuredTool`，名字规整成 `mcp_<server>_<tool>`（**只留 ASCII 字母数字下划线**，中文和连字符都会被 provider 拒）。同时保留 `mcp_call_tool` 元工具作为兜底，并维护 `MCPToolRegistry` 把绑定名反查回 `(server, 真实工具名)`；逐工具构造失败就整体退回元工具路径，不会因 schema 意外而失去工具能力。
5. **引用溯源**（`generation/citations.py`）：流式结束后，用正则把答案里的"第X条"与证据 chunk 的 `article_no ~ chunk_article_end` 区间对齐，产出 `{cited: [...], references: [...]}`。通过**输入字典里传一个可变 sink** 的方式带出来（探针验证过 `RunnableWithMessageHistory` 不会复制它），所以既不打断文本流、也不污染写入历史的 AI 消息。纯文本对齐，不额外调用模型，零成本。

### 2.8 MCP：客户端、工具桥接与本地 Server

**配置解析 `MCPClientManager.from_environment`（`mcp_client.py:426-433` + `_load_server_spec_items` `mcp_client.py:107-140`）**：
- 优先级：`MCP_SERVER_CONFIG_PATH` → `MCP_SERVERS_JSON`（整段 JSON，也可写成路径）→ 默认候选 `项目根/mcp_servers.json`、`backend/config/mcp_servers.json`。三种启用方式对应 README 第 5.3 节。
- 相对路径会相对项目根解析（`mcp_client.py:107-140`），`cwd` 同样（`MCPServerSpec.from_mapping` `mcp_client.py:38-60`），所以配置里能写 `"cwd": "backend"` 这种跨机器可移植的形式；容器里由 compose 环境变量指到 `/workspace/mcp_servers.json`。
- 结构容错：`{"servers":[...]}`、单个 `{name,command}` 对象、裸 list 都能读；缺 `name` 或 `command` 的条目静默丢弃（`MCPServerSpec.from_mapping` 返回 None）。所有解析异常一律返回 `[]` → 系统自动退回"纯本地检索+生成"。**这条降级链是我最想强调的健壮性设计**：MCP 配置坏掉不会让聊天挂掉。
- `MCPServerSpec` 是 `@dataclass(frozen=True)`，args 存 tuple、env 全转 str，类型固定防下游误改。

**工具发现 `MCPClientManager.list_tools`（`mcp_client.py:479-493`，长驻失败时退回 `_list_tools_ephemeral` `mcp_client.py:494-515`）**：遍历 servers，跳过非 `stdio`，`StdioServerParameters(command,args,env,cwd)` → `async with stdio_client(params)` → `ClientSession.initialize()` → `session.list_tools()`，每个 tool 归一化为 `MCPToolInfo(server_name, name, description, input_schema)`，`qualified_name` 是 `server.tool`。结果进 `_tool_cache`，`refresh=True` 才重扫。`inputSchema` 两种拼写都取。

**调用 `MCPClientManager.call_tool`（`mcp_client.py:524-563`，长驻分支走 `MCPConnectionPool.acall_tool` `mcp_client.py:345-364`）**：按 `server_name` 查表（未知 server → `KeyError`，不支持的 transport → `NotImplementedError`），再开一次 stdio 会话，`session.call_tool(tool_name, arguments)`，结果用 `_stringify_tool_content`（`mcp_client.py:172-192`）拍平成字符串：str 原样、dict → JSON、list → 逐段换行拼接、对象 → 优先 `.text`、再 `model_dump()`、最后 `str()`；若为空则回一个 `{server, tool, result}` 的 JSON。

**长驻连接（本轮实现，面试要能整段讲出来）**：

*改之前什么问题*——`list_tools` / `call_tool` 每次都用 `asyncio.run(...)` 新建一个 event loop，在里面 `async with stdio_client(params)` **fork 一个 python 子进程**、走完 `initialize()` 握手、只发一次请求，然后连进程带 loop 一起销毁。工具延迟的大头根本不是搜索本身，而是**解释器冷启动 + 一次完整握手**；另外 `asyncio.run` 在已经运行的事件循环里调用会直接抛 `RuntimeError`，这也是 `/chat` 当时必须把整条链丢进 `asyncio.to_thread` 的第二个原因。

*改之后的形状*（`agent/mcp_client.py`）：
- `MCPServerConnection`（`:213`）用 **`AsyncExitStack` 持有 `stdio_client` + `ClientSession`**：`enter_async_context` 进去、`initialize()` 一次、`list_tools()` 缓存下来；`stop()` 逆序退出栈——先关 session 再让 `stdio_client` 终止子进程，不留僵尸。
- `MCPConnectionPool`（`:291`）在**专用线程里跑一个专属事件循环**，每个 server 一条活连接。必须有专属 loop 的原因：`ClientSession` 与创建它的 loop 绑定，而调用方可能来自 FastAPI 的 loop、Streamlit 的主线程、或 `asyncio.to_thread` 的工作线程。
- **跨 loop 调用的两种写法**：同步侧 `asyncio.run_coroutine_threadsafe(coro, pool_loop).result(timeout)`；异步侧 `await asyncio.wrap_future(run_coroutine_threadsafe(...))`——后者让任意 loop 上的协程都能安全调到池子里的连接。
- **同一连接上并发是安全的**：我读过装的 SDK（`mcp 1.30.0`），`BaseSession` 有自增 `_request_id`、`_response_routers` 列表和后台 `_receive_loop` 按 id 派发响应（`mcp/shared/session.py:180-256`），所以多个 `call_tool` 可以复用同一条 stdio 通道。
- **失败处理**：调用异常时 `_guarded_call` 会 `restart()` 重连一次再试，仍失败才交回上层降级成错误文本；`asyncio.wait_for` 加 30 s 超时（`MCP_CALL_TIMEOUT`）。
- **生命周期挂在 FastAPI lifespan**：`RagService.__init__` 里 `mcp_manager.start()`，`lifespan` 的 `yield` 之后 `rag_service.shutdown()` → `pool.shutdown()`，容器停止时子进程被干净回收。
- **降级不中断**：`start()` 建不起任何活连接就返回 False，管理器自动退回"按调用新建会话"的旧路径；配置解析异常仍然一律空列表。

*实测收益*（用不联网的 `test/echo_mcp_server.py` 各跑 6 次取中位数）：单次工具调用 **长驻 1.9 ms vs 旧路径 284.8 ms（约 150×）**，代价是启动时一次性 **554 ms**。`list_tools` 从 311.8 ms 降到 0.1 ms（走缓存）。

*我顺手修掉的两个真 bug*：
1. 我自己的 `shutdown()` 先置 `_dead=True` 再 `submit()`，而 `submit()` 见 `_dead` 就抛异常——协程从未被 await（`RuntimeWarning: coroutine ... was never awaited`）。改成"提交完再置死"。
2. `mcp_servers.json` 里 `command: "python"` 依赖 PATH。不激活 `backend/.venv` 直接起服务时，子进程用的是系统 python，`import mcp` 失败，**整个 MCP 静默不可用**（这也解释了为什么 README 第 6.1 节的"先激活 venv"是承重的）。现在 `_resolve_python_command`（`mcp_client.py:14`）把裸 `python/python3` 解析成 `sys.executable`，并把该目录前置进子进程 `PATH`（`MCP_RESOLVE_PYTHON=0` 可关掉）。

*🔇 自用：这条的代价*——子进程生命周期变成我自己管（崩溃重连、退出清理、容器里的信号传递）；长驻 server 的内存不回收；stdio 单通道下并发仍受一个解释器限制。真要横向扩展，应该把 transport 换成 SDK 已支持的 **streamable HTTP**（`mcp/client/streamable_http.py`），让 MCP server 独立成服务——我选 stdio 长驻是因为改动最小、不引入端口与服务发现。

**桥接到 LangChain（`agent/tool_executor.py`，本轮已升级）**：**默认给每个 MCP 工具绑定它自己的 JSON Schema**。`build_mcp_tools` 用 `create_model` 把 `input_schema` 动态转成 pydantic 模型（类型映射 string/integer/number/boolean/array/object，`required` 决定必填），每个工具一个 `StructuredTool`，名字规整成 `mcp_<server>_<tool>`；`MCPToolRegistry` 负责把绑定名反查回 `(server, 真实工具名)`。
**旧版**只暴露一个通用元工具 `mcp_call_tool(server_name, tool_name, arguments)`：好处是加 server 不改代码，代价是没有 per-tool 校验、模型容易把 `arguments` 写成字符串、也容易选错工具。**取舍说清**：新版让 provider 直接看到每个工具的 schema（参数结构由模型侧强约束、误调用更少），代价是工具名必须规整（中文和连字符会被 provider 拒，`sanitize_name` 只留 ASCII 字母数字下划线）且要维护反查表。
**三层降级**：逐工具构造失败 → 退回 `mcp_call_tool` 元工具；`bind_tools` 也失败 → 退回不带工具的裸模型；MCP 长驻起不来 → 退回"按调用新建会话"。工具层出问题是**损失能力而不损失可用性**。
`has_tools()` 仍然表示"有没有配置"，但长驻起来后新增 `has_live_servers()`（握手成功且列到工具），`RagService` 的 metrics 里带 `mcp_live`，排查"模型为什么没调工具"时能一眼区分是没配、还是配了连不上。

**本地 Server `servers/web_search_mcp.py`**：`FastMCP("web-search", json_response=True)` + `@mcp.tool() web_search(query, max_results=5)`；`max_results` 夹在 1..10；实现是 GET `https://html.duckduckgo.com/html/`（带 Chrome User-Agent 防封），正则抽 `result__a` 的 href/title 与 `result__snippet`，再用 `re.sub(r"<.*?>","")` 去标签、`urljoin` 补全域名，返回 `{query,count,results}`；`__main__` 里 `mcp.run()`。**本轮把超时从 20 s 降到 8 s**（`SEARCH_TIMEOUT_SECONDS` 可配）：实测这台机器访问 DuckDuckGo 会读超时，20 s 会把一整轮对话拖死，8 s 快速失败让模型尽早改答。
- 为什么选它：**零密钥、零第三方 SDK**；`mcp_servers.json` 里当前**没有** `env.SEARCH_API_KEY`（README 示例里有），因为这条 DuckDuckGo 路径不需要 key。
- 🔇 自用：HTML 结构耦合，DuckDuckGo 改版即失效；换官方 Search API + 重试 + 缓存已列进计划。讲这块只说「零密钥、零 SDK 就能把外部搜索接进 MCP」。

### 2.9 记忆与会话 `memory/history_store.py`

**存储形态**：`chat_history/` 目录下**每个会话一个 JSON 文件**（文件名即 `session_id`，如 `chat_c014998452a0`），内容是 `message_to_dict` 序列化后的消息数组；另有 `.session_meta.json` 存 title/pinned/updated_at/manual_title，运行时每个写盘点还会产生一个 `<path>.lock` 边车文件（已进 `.gitignore`）。

**存储写入（本轮加固）**：`_atomic_write`（`history_store.py:27`）把四处写盘点（会话文件、`clear`、`.session_meta.json`、`save_history_messages`）统一改成**加锁 + 临时文件 + `os.replace` 原子替换 + `fsync`**。两个实现细节值得讲：
- 锁必须打在**稳定的 `<path>.lock`** 上。先给各自的临时文件 flock 是错的——每个写者锁的是自己的文件，根本不互斥。
- 锁文件也叫 `chat_xxx.lock`，会以 `chat_` 开头，所以 `list_session_ids`（`:445`）必须显式排除 `.lock`/`.tmp` 后缀，否则会话列表里冒出幽灵条目——**这个回归是我写单测时才逼出来的**（`test_lock_files_do_not_appear_as_sessions`）。`delete_history` 也会连带删锁文件。
- Windows 没有 `fcntl`，所以导入失败时退化为"仅临时文件 + 原子替换"，不阻塞。
- 摘要用的轻量模型改由 `core/llm_factory.build_chat_model` 提供（`_build_light_model`，`:59`），与生成链路共用同一套回退顺序。

**旧缺陷 A8 已修**：摘要 prompt、transcript 拼接、摘要消息构造里原先写的是 `"\\n"`（字面反斜杠+n 两个字符），落盘的摘要消息里会显示可见的 `\n` 文本而不是换行。本轮 4 处全部改成真换行，并把"摘要消息里不出现字面反斜杠n"作为回归点。

**`FileChatMessageHistory.add_messages`（`history_store.py:302-320`）**——压缩的触发点：
`读全量 messages` + 新消息 → `_compress_messages` → 序列化 → **`_atomic_write`（`.lock` 互斥 + 临时文件 + `fsync` + `os.replace`，`history_store.py:27-50`）** → `_touch_session_updated_at`。
即：**落盘的已经是压缩后的**，原始完整记录不保留。这是有意的（磁盘即上下文预算），但意味着不可回放完整对话，做数据分析要另开审计日志。

**三层压缩 `_compress_messages`（`history_store.py:188-293`）**：
1. **分流**：`_is_summary_message` = `type=="system"` 且 content 以 `[SESSION_SUMMARY]` 开头（`history_store.py:85-91`）。多个旧摘要只取**最后一条**做增量基线（`replace(tag,"",1)` 剥掉前缀）。
2. **切轮次** `_split_rounds`（`history_store.py:164-178`）：遇到 `human` 且当前桶非空就封桶、开新桶 → 一轮 = 一次用户发言 + 其后续（含多条 AI/工具消息）。这比"严格 1 user + 1 ai"更贴合实际（一轮里可能有工具轨迹）。
3. **滑动窗口**：保留最近 `memory_keep_recent_rounds=3` 轮；`summary_trigger_rounds` 在读取时做了 `max(keep+1, configured)` 夹紧（`history_store.py:213`），保证 trigger 一定大于窗口，否则"所有轮既保留又被摘要"逻辑矛盾。
4. **摘要**：仅当 `summary_enabled && total_rounds >= trigger && older_rounds 非空`。`_summarize_messages`（`history_store.py:119-163`）把待摘要消息拼成 `[用户]/[助手]/[系统]` transcript，喂 `_build_light_model()`（现为 `core/llm_factory` 的轻量模型 `qwen3.8-flash`），提示词要求：保留关键事实/诉求/结论/未解决问题、删寒暄重复、中文 6–12 条要点、**在旧摘要基础上增量更新而非重复**。输出再截到 `memory_summary_max_chars=1500`。模型异常 → `_fallback_summary`（旧摘要 + transcript 拼接后截断），**保证压缩永不因外部依赖失败而中断对话**。
5. **重建**：`[SystemMessage(摘要)] + flatten(recent_rounds)`。
6. **Token 预算裁剪**（`history_store.py:254-272`）：`max(200, 4000)`；while 条件是 `超预算 and len(recent_rounds) > 1`，每次从头部删一轮并重建数组。**下限 1 轮是硬保护**——宁可超预算也不能把对话裁成只剩摘要（否则最后一问完全没有上下文）。测试里明确锁住了这个边界行为。

**token 估算（`history_store.py:64-78`）**：`max(1, len(content)//2) + 6`。依据是中文 1 token ≈ 1.5–2 汉字，取 len/2 折中，`+6` 是角色/结构包装开销。注释里写清"目标是稳定控上限，不追求逐 token 精确"。requirements 里装了 `tiktoken` 但主链路不用——**别在简历写"tiktoken 精确计费"**，Qwen 的 tokenizer 与 cl100k 并不同源，用近似值反而是更诚实的工程选择。

**可观测性**：`_debug_log`（`history_store.py:53-57`）由 `memory_compression_debug=True` 开关，打印"输入消息/token、轮次切分、是否触发摘要、预算裁剪、输出 token/保留轮次"。实测跑单测时输出形如 `触发预算裁剪: 当前token=569, 预算上限=200` / `压缩完成: 输出消息=3条, 输出token=155/200, 是否含摘要=True, 裁剪轮次数=3, 保留轮次=1`。面试被问"你怎么证明压缩在生效"，直接放这段日志。

**会话元数据（`history_store.py:354-479`）**：
- `set_session_title(manual=True)` 会写 `manual_title: true`；`set_auto_session_title` **只在既无 title 又非 manual 时**写入（`history_store.py:409-417`）→ 用户改名永不被自动标题覆盖。
- `list_session_ids`（`history_store.py:426-444`）只认 `chat_` 前缀文件；排序键 `(0 if pinned else 1, -updated_at, id.lower())` → 置顶优先、其次最近活跃、再按 id。旧会话没有 `updated_at` 时回退到文件 mtime（`get_session_updated_at`），向后兼容。
- `replace_history_message(session_id, index, content)`（`history_store.py:416-423`）：越界或非 `ai` 类型抛 `IndexError`；用 `model_copy(update={"content": ...})` 替换（保持消息 id/type 不变），再以 `compress=True, touch=True` 存回——**重新生成复用同一套压缩器**，不产生第二份口径。
- `save_history_messages(..., compress, touch)`（`history_store.py:399-413`）是给"临时会话前缀"和"替换消息"共用的底层写盘。
- `delete_history` 同时删文件与 meta 条目；`clear()` 写空数组。

**为什么摘要对 UI 不可见**：三处都按 `memory_summary_tag` 过滤——`/sessions`（`api/main.py:113`）、Streamlit `load_messages_from_history`（`app/streamlit_chat.py:51-53`）、以及 `_is_summary_message` 自身。它承担的是**给模型的长期记忆**，不是给用户看的聊天记录。

### 2.10 API 层 `backend/api/main.py`

**生命周期（`main.py:39-44`）**：`@asynccontextmanager lifespan` 里把 `RagService()` 和 `KnowledgeBaseService()` 挂到 `app.state`。原因：构造一次要连 Chroma、建 embedding client、扫 MCP 配置，绝不能按请求 new（`大模型面试.md` Q94 有完整口径）。CORS 从 `CORS_ORIGINS` 逗号分隔解析，默认 `localhost:5173`/`127.0.0.1:5173`，compose 里再加 `:8080`；`allow_credentials=True` + 显式 origin 列表（不能用 `*`）。

**接口清单与实现要点**：

| 方法 | 路径 | 细节 |
|---|---|---|
| GET | `/health` | `{"status":"ok"}`，给 Docker/compose 探针用 |
| GET | `/sessions` | 返回全部会话：id、title、pinned、ISO8601 `updated_at`、messages（role 归一为 user/assistant，**过滤内部摘要**）。整体包 `try/except` → 500 `无法读取会话列表` |
| PATCH | `/sessions/{id}` | 重命名，`title` 1..80 字，标 `manual=True` |
| DELETE | `/sessions/{id}` | 删历史 + 元数据 |
| POST | `/sessions/{id}/pin` | `{pinned: bool}` |
| POST | `/chat` | SSE，见下 |
| POST | `/upload` | 单文件 TXT |

**安全细节（会被问到）**：
- `_validate_session_id`（`main.py:136-139`）：`re.fullmatch(r"chat_[A-Za-z0-9_-]{1,120}", session_id)`。因为 session_id 会**直接当文件名**拼进 `chat_history/`，不校验就存在 `chat_../../etc/passwd` 这类路径穿越；`fullmatch` + 白名单字符 + 长度上限，把危险输入挡在 422。`/sessions/{id}` 的 PATCH/DELETE/pin 都先走 `_require_session`（校验 + 存在性 404）。
- `Pydantic` 边界：`question` 1..20000 字、`title` 1..80 字、`regenerate_message_index >= 0`（`main.py:65-71`）。
- 返回体一律 `JSONResponse`/纯文本，无用户可控 HTML 回显；HTML 渲染与消毒放在前端。
- **接口治理（本轮已落地）**：六个路由统一挂 `require_token`（`API_AUTH_TOKEN` 未设即不校验，本机开发零摩擦；设了则接受 `Authorization: Bearer` 或 `x-api-key`）；`/chat`、`/upload` 挂令牌桶限流（5 rps / 突发 10，超限 429）；`/upload` 有 20 MB 上限（413）与非 UTF-8（400）；每请求落一行 `RAG_TRACE`。
- 🔇 自用两处缺口（不主动说）：① **前端 fetch 没有任何一个带令牌头**，所以真设了 `API_AUTH_TOKEN`，网页会全量 401、只有 curl 与 `/docs` 能用——补法是 `apiBase` 旁边加统一 `authHeaders` 与 `request()` 封装；② 没有用户体系与会话归属校验，`session_id` 由客户端自由传，所以这是**共享密钥**而不是身份认证。

**`POST /chat` 的 SSE 实现（`main.py:208-311`，全项目最需要讲清楚的一段；本轮已重写）**：

1. session_id 缺省时服务端生成 `chat_{uuid4().hex[:12]}`，并用 `event: session` 首帧把 id 回给前端——这样前端刷新前就拿到了权威 id，不必二次请求。
2. **真 token 流式（本轮改动）**：直接 `async for chunk in rag_service.chain.astream(...)` 在同一事件循环上逐块 `yield`，**删掉了旧版的三层结构**（`asyncio.to_thread` + `asyncio.Queue` + `run_coroutine_threadsafe`）和 **32 字切片**。旧版之所以要那套，是因为链是同步 `RunnableLambda`；链改成 async 生成器后，工作线程和切片都失去存在理由。实测一次真实提问产出 **311 个内容帧、首帧内容 1523 ms**。
3. 事件类型现在是 6 类：`session` / 无名 `data`（文本增量）/ **`sources`（引用溯源）** / **`trace`（本次链路指标）** / `error` / `done`。`sources` 载荷是 `{cited:[{article,source,chapter,section,evidence_index,expanded,preview}], references:[...]}`；`trace` 载荷是 `{session_id, question_chars, answer_chars, latency_ms, aborted, search_query, rewritten, evidence_chunks, expanded_chunks, reranked, tool_rounds}`。响应头仍是 `Cache-Control: no-cache` + `X-Accel-Buffering: no`（后者对 SSE 是必需的，否则代理会攒着不发）。
4. **停止生成的语义变了，要能说清**：客户端 `AbortController.abort()` → 生成器抛 `asyncio.CancelledError` → 我记录一条 `aborted=true` 的 trace 后 re-raise。因为生成器被丢弃，`RunnableWithMessageHistory` 的收尾不执行，**这一整轮问答都不会写入历史**（旧版是 worker 继续跑完、把完整答案落盘，导致"UI 显示半截、刷新后变全文"的不一致）。新语义更自洽：磁盘上只有真正交付过的对话。代价是停止时已生成的部分文本会丢失，且用户的这一问也不留痕。
5. `sources`/`trace` **不会进历史消息**：它们走的是我在输入字典里传进去的可变 sink（`sources_sink` / `metrics_sink`），探针验证过 `RunnableWithMessageHistory` 不会复制这个 dict，而写入历史的仍是拼接后的纯文本 AI 消息。这样既不打断文本流，也不会让溯源 JSON 污染下一轮的模型上下文。
6. 异常兜底：链内异常 → `event: error`，**这一帧的文案固定**为"回答生成失败，请检查服务配置后重试"，堆栈只进 logger；注意这个分支**不再补 `done` 帧**，前端靠流自然结束收尾。HTTP 层是另一套：4xx 逐个给中文 detail（422/415/413/400/401/409/429），只有 5xx 兜底成通用文案；外层再兜一层，保证客户端总能拿到一个终止事件。`finally` 里删除重新生成用的一次性临时会话。

**访问控制与可观测性（本轮新增）**：
- `require_token`（`main.py:107`）：只有设了环境变量 `API_AUTH_TOKEN` 才生效，接受 `Authorization: Bearer <token>` 或 `x-api-key`；未设置时全部放行，**保持本机开发零摩擦**（这是刻意的行为兼容设计，不是我忘了加鉴权）。
- `TokenBucket`（`main.py:79`）：按客户端主机限速，默认 5 rps / 突发 10，超了返回 429。进程内内存桶，多 worker 下不共享——要真做限流应换 Redis。
- `_trace`（`main.py:147`）：每请求输出一行 `RAG_TRACE {json}`，把召回条数、扩展条数、是否精排、是否改写、工具轮次、字符量、耗时打在一条记录里；同时经 `event: trace` 给前端（Vue 只在 `import.meta.env.DEV` 下渲染成一行灰字，正式界面不打扰用户）。这解决了我以前"只有 print、无法回答这一问到底慢在哪"的问题。
- `/upload` 加了 20 MB 体积上限（413）。

**重新生成（`main.py:159-189` + `212-224`）——这是我认为设计得最巧的一段**：
- 请求带 `regenerate_message_index`（前端可见消息数组下标）。服务端先 `_require_session`，再取原始消息列表并构造 `visible_indexes`（只数 human/ai，**跳过内部摘要**），从而把"前端下标"映射到"磁盘真实下标"——这与 `/sessions` 的过滤口径完全一致，两边必须同步。
- 四道校验一律返回 **409 冲突**（而不是 4xx 各给一个码，语义是"你的请求引用的状态已经不成立"）：目标下标越界 → `目标回答已不存在`；目标不是 ai 消息 → `目标消息不是助手回答`；往前找不到 human → `找不到对应的问题`；**把磁盘上那条问题与请求带的 question 做 strip 比对**，不一致 → `问题与目标回答不匹配`（防止前端下标漂移后张冠李戴）。会话本身不存在则先被 `_require_session` 挡成 404。
- 执行方式：新建一次性临时会话 `regen_{uuid4().hex}`，把**目标问题之前**的历史原样写进去（`compress=False`，避免压缩改变前缀），用这个临时 id 跑链；生成完用 `replace_history_message(session_id, 真实下标, 全文)` 覆盖旧答案并**走同一压缩器落盘**；`finally` 里 `delete_history(临时会话)`。
- 妙处：**不改 LangChain 链就能实现"用历史前缀重新回答某一轮"**，且临时文件不污染会话列表（`list_session_ids` 只认 `chat_` 前缀）。
- 注意 `generated_parts` 只在 regenerate 分支累积，正常对话直接流式返回。

**`POST /upload`（`main.py:264-282`）**：只收 `.txt`（否则 415）、空文件 422、`raw.decode("utf-8-sig")` 兼容带 BOM 的中文文本（`UnicodeDecodeError` → 400）、其余异常统一 500 `文件入库失败`（细节只进 logger）。入库调用 `asyncio.to_thread(service.upload_by_str, ...)`，因为 embedding 是同步网络 I/O，不能阻塞 loop。

### 2.11 前端 Vue3（`frontend/src/App.vue` + `style.css`）

**形态**：单文件组件、Composition API `<script setup>`、无 vue-router / 无状态库——所有状态是本组件的 `ref`。这是刻意保持最小：一个聊天页不需要路由。依赖只有 `vue` / `marked` / `dompurify`，构建靠 Vite 6。

**状态**：`sessions / activeId / messages / question / busy / error / chatPane(ref) / searchText / editingSessionId / editingTitle / openMenuSessionId / copiedMessageIndex / activeController`。派生用 `computed`：`activeTitle`、`visibleSessions`（标题小写 includes 过滤，**纯前端过滤，会话量小不需要后端搜索接口**）。

**`streamQuestion(text, replaceIndex)`（`App.vue:154-240`）关键点**：
1. 首发时 push 两条（user + 空 assistant），把空 assistant 的**对象引用**存进 `answer`，后续 `answer.content +=` 直接改响应式对象——不需要每条都 splice。
2. 重新生成时传 `replaceIndex`：先备份 `previousAnswer`、清空原气泡复用同一下标；失败（非 abort）则 `answer.content = previousAnswer` **回滚旧答案**；首发失败且内容为空才 `pop()`。
3. `fetch` + `AbortController` + `response.body.getReader()` 手解 SSE：
```js
pending += decoder.decode(value, { stream: true });
const blocks = pending.split('\n\n');
pending = blocks.pop() || '';          // 关键：保留不完整的尾块，等下一段拼上
```
   每个 block 用正则取 `event:` / `data:`；`event:session` 更新 `activeId`（且判 `!controller.signal.aborted`），`event:error` throw，无名 `data` 累加 `answer.content`。`decoder.decode(value, {stream:true})` 是**中文场景的必需细节**：网络 chunk 在任意字节处断开都可能把一个 3 字节的 UTF-8 中文字符切成两半，不带 `stream:true` 就会解出替换符。后端现在按模型增量成帧（不再做 32 字切片），但传输层仍可能在任意字节处断开——所以 `stream:true` 这一层不能省，两层要分清。
4. 每帧后 `await scrollBottom()`（`nextTick` 后设 `scrollTop = scrollHeight`）。
5. `finally` 复位 `busy`/`activeController`。发送按钮 `busy` 时切换成"停止"，`@click="busy ? stopGeneration() : send()"`。
6. 流结束后 `await loadSessions()` 并**用服务端返回的 messages 覆盖本地**——即"服务端权威 + 客户端乐观"的收敛：落盘的历史是压缩过的，客户端必须以后端为准。

**会话管理 UI**：`newChat` 只清本地状态、**不请求后端**——真正的会话在第一次提问时由后端 SSE 首帧创建；`beginRename/saveRename/cancelRename` 用行内 `input`（`data-session-title` 属性定位并 `focus()`，Enter 保存、Esc 取消、`@click.stop` 防冒泡触发切换会话）；`togglePin/deleteSession` 走对应 REST；删除前 `window.confirm`；删除当前会话则 `newChat()`。所有失败写 `error.value = result.detail`。

**渲染与安全**：`renderMarkdown = DOMPurify.sanitize(marked.parse(text))`，助手消息 `v-html`，**用户消息用 `{{ }}` 插值**（Vite 默认转义）。这个组合是必答题：LLM 输出的 markdown 里可能夹 `<img onerror>`（间接 prompt injection → XSS），`marked` 直出 `v-html` 就是存储型 XSS，DOMPurify 是这层的唯一防线。空内容且 busy 时占位显示"正在分析…"。

**其它**：`copyAnswer` 用 `navigator.clipboard.writeText`（Markdown 原文，不是渲染后 HTML），成功把该条按钮文案切成"已复制"、1.5s 后复位；`regenerate(index)` 先 `previousQuestionFor(index)` 往前找最近的 user 文本，找不到就报"找不到该回答对应的问题"；`uploadFile` 走隐藏 `<input type=file accept=".txt">` + `FormData`，结果写进 error 条（成功失败同一个位置）；`onMounted` 拉会话列表并默认打开第一条，失败提示"请确认 FastAPI 已启动"；输入框 `@keydown.enter.exact.prevent="send"`（Shift+Enter 换行）；欢迎页两个建议问题直接给 `question` 赋值不发送。样式在 `style.css`（本轮新增引用条与 trace 行样式），无 UI 组件库。

**引用溯源展示（本轮新增）**：
- SSE 解析里多了两个分支：`event: sources` 把载荷挂到 `answer.sources`，`event: trace` 挂到 `answer.trace`。
- 助手气泡下方渲染"引用条文 N 处 · 展开/收起"，展开后是一条条 `第X条 + 来源 + 原文预览`，自动补齐的邻条会多一个"相邻条文自动补齐"小标签。**默认折叠**，不抢正文注意力。
- 一个坑：流结束后我会 `loadSessions()` 用后端数据覆盖本地消息数组，而后端历史里**不存** sources/trace（它们只是本次生成的附属信息）。所以覆盖前先把按位置的 `sources/trace` 备份下来、刷新后回填，否则引用条会闪一下消失。
- trace 行只在 `import.meta.env.DEV` 下渲染，正式界面无感。
- **可说的边界**：溯源是**本次会话内**的，不落盘；要跨刷新保留就得把引用写进消息 metadata 或单独存一份，那是下一步。

### 2.12 保留的 Streamlit Demo（`backend/app/streamlit_chat.py`，966 行）

定位是**算法调试台**，不迁就产品形态。要点：
- **路由靠 query params**：`_consume_query_action()`（`streamlit_chat.py:71-102`）读 `?action=new|open|delete|pin&sid=`，改 `st.session_state` 后 `st.query_params.clear()` + `st.rerun()`。侧边栏会话列表其实是**拼 HTML 字符串的 `<a href="?action=...">`**（`_render_sidebar_history`），配合大段内联 CSS 做成现代 IM 观感。
- `load_messages_from_history`（`streamlit_chat.py:37-57`）过滤 `[SESSION_SUMMARY]`，把 LangChain 消息映射为 `{role,content}`，空会话给默认问候语。
- **流式渲染两段式**：先 `st.empty()` + `class="stream-output"`（`white-space: pre-wrap`）显示纯文本转义结果，流结束后 `placeholder.empty()` 再 `render_bubble` 出 markdown 气泡。原因写在注释里：markdown 结构会"先蹦出来"（`###` 边流边渲染很跳）。这是**体验与正确性之间的显式取舍**。
- **本轮被迫改动**：链改成 async 生成器后，`rag_chain.stream(...)` 会直接抛 `Cannot stream a coroutine function synchronously`，所以 demo 改调 `RagService.stream_sync(prompt, session_id)`（`app/streamlit_chat.py:948`）——同步生成器，内部用独立线程 + 独立事件循环驱动 `astream`，逐块取回。这个改动本身也是一个很好的面试例子：**LangChain 的同步与异步流式接口不互通**，我是先用探针脚本实测出 `.stream()` 报错、`.astream()` 正常且历史仍写入，才决定加同步桥的。
- **DOM 搬运 hack**：`components.html` 注入 `+` 按钮后用 JS 把它 `insertBefore` 到 `[data-testid="stChatInput"]` 旁边（含 `setTimeout(moveBtn,200)` 重试）；停止按钮同理是把 Streamlit 原生 `headerStopSequence` 按钮改 class/定位搬进输入区。这类跨 iframe 操作父文档的技巧是这个 demo 的技术含量所在，也说明它不适合生产。
- 上传：`+` 展开 `st.file_uploader(type=["txt"])`，成功后把结果作为 assistant 气泡追加并 rerun——这条后来被合并进 Vue 页。
- 内联 SVG 头像、气泡配色、隐藏 Streamlit 工具条/装饰线等约 530 行内联样式（`app/streamlit_chat.py:215-746`）。

### 2.13 部署 `Dockerfile` × 2 + `docker-compose.yml`

- **backend**：`python:3.11-slim` → `COPY . /workspace/backend` → `pip install -r requirements.txt` → `PYTHONPATH=/workspace/backend` → `CMD uvicorn api.main:app --host 0.0.0.0 --port 8000`。镜像里不含数据，运行时由 compose 挂载。
- **frontend**：multi-stage。`node:20-alpine` 装依赖 + `npm run build`，产物 `/app/dist` 拷进 `nginx:1.27-alpine`，`EXPOSE 80`。价值：运行镜像只带 nginx（几十 MB vs 几百 MB），且不含 node_modules 与源码。
- **compose**：两服务。backend `env_file: .env` + `PYTHONPATH` + `MCP_SERVER_CONFIG_PATH=/workspace/mcp_servers.json` + `CORS_ORIGINS`（含 `:8080`）；`ports 8000:8000`；bind mount `./data`、`./chroma_db`、`./chat_history`、`./md5.text`（可变状态）与 `./mcp_servers.json:ro`（只读，防容器内篡改）。`restart: unless-stopped`；frontend `ports 8080:80`、`depends_on: backend`。
- **三个必须知道的坑**：
  1. `EXPOSE 8000` 只是元数据声明，真正映射靠 `ports: "8000:8000"`。
  2. `depends_on` 只保证容器启动顺序，**不保证 FastAPI 已 ready**——前端首屏会报"请确认服务已启动"，需要 healthcheck 或重试。
  3. 容器内 `localhost` 指容器自己；浏览器访问的是宿主机端口。前端默认打 `http://localhost:8000`，因此宿主机浏览器可用，但若把前端暴露给他人访问，其浏览器会去连**访客自己的** localhost:8000 → 必须显式设 `VITE_API_BASE_URL`。
- **与 README 不一致（我实测发现的，要么改文档要么补代码）**：README 第 6.4 节写"前端 Nginx 将 `/api` 请求转发到后端"，但仓库里**没有 `frontend/nginx.conf`**，`frontend/Dockerfile` 也没有 `COPY nginx.conf`。当前前端是**跨域直连 8000 端口 + 后端 CORS** 的方案。补法：写一个含 `location /api { proxy_pass http://backend:8000; proxy_buffering off; }` 的 nginx.conf 并在 Dockerfile 里 COPY（`proxy_buffering off` 对 SSE 是必需的）。

### 2.14 测试与调试脚本 `backend/test/`

| 文件 | 类型 | 覆盖 | 外部依赖 |
|---|---|---|---|
| `test_memory_compression.py` | unittest，6 例 | 未达阈值不摘要、达阈值生成摘要且保留 4 轮、超预算删最旧轮、模型异常走 fallback、`[SESSION_SUMMARY]` 识别、**幂等性** | 无（patch 掉摘要） |
| `test_step1_metadata.py` | unittest，6 例 | chunk 统计打印；第一章末条应为"第十二条"；首章覆盖到第十二条；**chunk 不跨章**；元数据字段齐全；缺失率 ≤5% | 读 `data/中华人民共和国刑法.txt`，无网络 |
| `test_batching.py` | unittest，2 例 | 23 条切成 `[10,10,3]` 且顺序/元数据对齐；长度不等抛 `ValueError` | 无（`FakeChroma` 桩） |
| **`test_agent_stream.py`（新增）** | unittest，4 例 | 纯文本按**多个增量**产出（不是整段一次返回）；工具调用被反查成 `(server, tool)` 并执行、ToolMessage 回喂；引用写入 sink；**改写模型挂掉时检索回退原问题** | 无（假 model + 假执行器） |
| **`test_api_stream.py`（新增）** | unittest，8 例 | SSE 帧数 ≥4 且拼接正确、`sources/trace/done` 事件齐全、trace 指标可读、新 session_id 格式、非法 session_id 422、重生成目标缺失 404、未设令牌时放行、设了令牌后 401/Bearer/x-api-key、限流 429 | 无（注入假链 + 临时会话目录） |
| **`test_retrieval_enhancements.py`（新增）** | unittest，15 例 | 中文数字转换 10 组；邻条扩展双侧/不跨节/预算约束；精排无密钥保序、按分数重排并写 `rerank_score`、HTTP 异常降级、结构不认识降级、漏返回不丢文档；引用抽取与未引用证据列表 | 无（`requests.post` 打桩） |
| **`test_chunk_split_and_storage.py`（新增）** | unittest，9 例 | 短条不切、按 `（一）（二）` 切且首片保留条号头、无标记退句号、无句号硬切、分片元数据 `article_piece/total`；原子写无 `.tmp` 残留、**锁文件不被当成会话**、重复写仍是合法 JSON、删除连带锁文件 | 无（tempfile） |
| **`test_mcp_tool_schema.py`（新增）** | unittest，13 例 | 工具名只留 ASCII、注册表反查、`input_schema`→pydantic 类型与必填、空 schema 也能建工具、无 server 时 `start()` 为 False、`python` 解析成当前解释器且可用 env 关掉、**真起 stdio 子进程验证长驻 list/call/并发/未知 server/幂等 shutdown** | 前 8 例无依赖；后 4 例起本地 `echo_mcp_server.py`（不联网） |
| `validate_memory_compression.py` | 演示脚本 | `temp_config` 临时改配置 + mock 摘要，打印三种场景前后 token/轮次；`tempfile` 跑真实落盘回读 | 无网络 |
| `preview_hybrid_recall.py` | 演示脚本 | 固定 query 打印 hybrid 配置、命中数与每条证据 | 需要 API Key |
| `echo_mcp_server.py` | **测试夹具（新增）** | 不联网的最小 MCP server，只回声，供长驻连接测试与延迟测量使用 | 需要 `mcp` 包 |

- 测试写法上的两个自觉：`setUp/tearDown` 备份并还原 `config`，避免污染其它用例（因为配置是模块级可变全局）；压缩测试**mock 掉模型**，保证 CI 不依赖外部服务、断言的是策略而非摘要质量。
- **覆盖缺口（自己列出来）**：`/chat` SSE、重新生成下标映射、MCP 客户端、混合召回融合、前端均未纳入自动化。前四类是可写的 API/单元层缺口，值得作为下一步。

---

## 3. 短答库 · 62 道易考题（每题 2–3 句说完）

**用法**：只背引用块里的句子；括号是"被追问时的第二句"，不用一次讲完。所有数字都是当场实测的。
**规则**：这些句子**只讲已实现和已验证的部分**，不自曝短板；短板信息一律在第 4 节与 11.5，心里有数即可。
**第二层追问在第 13 节：82 组、108 个追问层，按一次请求真实走过的路分八章（前端显示 → 前后端交互 → 后端接收与治理 → 链/Agent/工具编排 → 检索算法 → 分块入库 → 记忆存储 → 测试与口径），被连环追问时按章往下走。**

### A. 分块与入库（8）

**Q1 你的向量分割怎么做的？**
> 三步：先清洗掉目录、书名、修正说明这些头部噪声；再用行级状态机把正文解析成以"条"为单位的结构化单元；最后在同一个章/节作用域内按条贪心合并到 600 字上限。刑法解析出 452 个条单元、130 个 chunk，平均 441 字，严格不跨章。

**Q2 为什么不用固定 token 切分？**
> 法条的构成要件经常是"有下列情形之一的……（一）（二）（三）"，固定切分会把一款切两半，检索回来是残缺条文。所以我让"条"成为不可分的原子单位。

**Q3 chunk 重叠怎么设的？**
> 设 0，是显式选择。法条自包含，重叠会把同一条复制进两个 chunk，同时污染 BM25 词频和 RRF 的去重键。要串上下文我用元数据扩邻条，不靠文本重叠。

**Q4 单条法条超过 600 字怎么办？**
> 现在会**按款/项二级切分**：`split_long_article` 优先按行首的「（一）（二）」、`(1)`、`1.` 标记切，没有标记退到句号边界，两者都没有才按上限硬切。实测同一部刑法重新切分后：chunk 数 128 → **130**，最长 chunk 825 字 → **600 字**，超限（>600）数量 **0**。

**Q5 元数据存了什么？有什么用？**
> **11 个字段**：source、create_time、operator、part、chapter、section、article_no、article_end、chunk_article_end，本轮又加了 `article_piece` / `article_piece_total`。它让模型知道"引用的是哪条、这段覆盖到哪条"，同时支持章节过滤和后续扩邻条检索。

**Q6 重复入库怎么处理？**
> 对**清洗后的文本**算 MD5 存进 `md5.text`，命中直接返回 `[Repeat]`。取清洗后而不是原始字节，是为了让同一部法的空行、目录差异也能识别为重复。

**Q7 为什么写库要分批？**
> DashScope 的 embedding 单次调用上限 10 条，而 `Chroma.add_texts` 内部就会调 embedding，所以必须在写入侧按 10 条切；128 个 chunk 是 13 批，有 2 条单测锁这个行为。

**Q8 向量库为什么选 Chroma？**
> 本地持久化零运维，`PersistentClient` 一个目录就能 bind mount 进容器。真正瓶颈是 BM25 全量常驻内存，不是向量层；换 Milvus 或 pgvector 只要实现 `VectorStoreService` 那两个方法。

### B. 混合召回（9）

**Q9 混合召回的具体步骤？**
> 向量 top20 和 BM25 top20 依次召回（同一协程里顺序跑，两路都是同步 I/O，我没有并发化），用统一的文档键认出同一篇，再用 RRF(k=60) 按名次融合。参数是 vector_k=20、bm25_k=20、final_k=6。

**Q10 为什么不能只用语义检索？**
> 语义检索对法条编号和精确术语不敏感，问"第二十五条"或"拘役"可能返回语义相近但错的条文；BM25 又完全不懂同义改写。两路的错法不一样，所以互补。

**Q11 BM25 的中文怎么分词？**
> 字符级——逐字符保留、只去空白。不引 jieba 是因为切错"故意杀人"就直接丢召回，字符级更稳；代价是词表膨胀、k1/b 语义变弱。

**Q12 BM25 索引什么时候重建？**
> 按**内容指纹**判断：条数 + 内容总字数 + 最新 create_time + 首尾文档键（`_corpus_fingerprint`，`hybrid_retriever.py:50-61`）。本轮把原来"只看条数"的弱点修掉了——"删一条加一条、内容变了条数没变"现在会触发重建，单测里直接断言这一点。

**Q13 融合为什么用 RRF，不加权求和？**
> 向量给余弦距离、BM25 给无上界的词频分，量纲不可比；归一化再加权要为每个 query 调 α。RRF 只看名次免调参，公式是 `Σ 1/(60+rank)`。

**Q14 rrf_k=60 起什么作用？**
> 平滑名次影响，压住"某一路排第一"的绝对优势，让两路都提名的文档稳定胜出。60 是论文默认值，我只对比了 20/40/60，提升不大就保留默认。

**Q15 两路结果怎么认出是同一篇文档？**
> 用 `source|chapter|article_no|chunk_article_end` 加内容前 120 字的哈希做键。前四段是语义键，尾部哈希兜住"元数据相同但内容不同"。

**Q16 top_k 怎么定的？**
> 融合前每路 20、融合后取 6。20 是给 RRF 足够的交叉投票样本，6 是 prompt 里放得下又不稀释注意力——两个值都做成配置项（`hybrid_vector_k`/`hybrid_final_k`），我按标注集继续调。

**Q17 有 reranker 吗？**
> **本轮加了**：RRF 先出 20 条候选，再用 DashScope `gte-rerank-v2` 精排出 top6 进 prompt（`retrieval/reranker.py`）。任何失败——无密钥、超时、返回结构不认识——都退回 RRF 顺序，精排是增强项，不能变成单点故障。API 少返回的下标我补在尾部，避免静默丢证据。（被问"效果怎么证明"→ 答 63 个单测 + 每请求 trace + 我正在建标注集，不主动展开）

### C. Prompt 与生成（6）

**Q18 prompt 怎么组织的？**
> 五段：角色设定、输出结构（⚖️ 初步判定 / 🔍 深度分析 / ⚠️ 风险预警与待核实点 / 📜 免责声明四个 `###` 标题）、**六条**规则、本地检索证据、可用 MCP 工具目录；后面接历史消息和当前问题。

**Q19 怎么降低幻觉？**
> 三层：证据显式进 prompt；一条都没召回时输出"无相关参考资料"而不是空串，明确告诉模型没证据；规则里写死"严格禁止编造法条、数据或外部查询结果"，并要求末尾给免责声明。

**Q20 检索为空会发生什么？**
> `_format_document` 返回"无相关参考资料"，模型被要求诚实说明本地知识库没有依据，工具可用时才允许它去查外部。这是最便宜的防幻觉手段。

**Q21 用的什么模型？为什么是 Qwen？**
> 主模型 `qwen3.8-max`、摘要与改写用 `qwen3.8-flash`、向量 `text-embedding-v4`，都走 DashScope。这里有个**我自己扫出来的坑**：旧默认型号 `qwen3-max` / `qwen-turbo` 在本账号实测返回 404 `Model not exist`（`GET /models` 的 182 个模型里没这两个名字），所以我把模型名全部改成环境变量可覆盖，并用 `GET /models` 实测校正了默认值。选 Qwen 的理由不变：中文法律语料好、一个 Key 同时有对话/embedding/rerank、国内网络稳定，本地单卡 4090 跑不动这个量级的对话推理。

**Q22 摘要为什么用轻量模型？**
> 摘要不需要最强推理但触发频繁、成本敏感，所以走轻量档 `qwen3.8-flash`（`LIGHT_MODEL_NAME` 可覆盖）：便宜、延迟低，输出更短更稳，不容易反向膨胀。

**Q23 temperature 这些参数调过吗？**
> 本轮显式设成 **0.2**（`core/llm_factory.py`，`CHAT_TEMPERATURE` / `LIGHT_TEMPERATURE` 可覆盖），理由是法律问答要可复现、不要发挥。还没有系统扫过温度曲线，这点要诚实。

### D. Agent 与 MCP（7）

**Q24 你的 Agent 是 ReAct 吗？**
> 不是。它是基于 function-calling 的工具循环：模型返回 tool_calls 我就执行、把结果作为 ToolMessage 回喂。没有显式的 Thought/Observation 文本协议，也没用 LangGraph。

**Q25 循环具体怎么跑？**
> 最多 3 轮。每轮没有工具调用就直接返回文本；有就执行全部调用、回填结果继续。3 轮用尽后再强制调用一次并取它的文本，保证一定有面向用户的答案。

**Q26 工具怎么暴露给模型？**
> **本轮改成逐工具真实 schema**：把 MCP 的 `input_schema` 用 `create_model` 动态转成 pydantic 模型，每个工具一个 `StructuredTool`，工具名规整成 `mcp_<server>_<tool>`（只留 ASCII，中文和连字符会被 provider 拒），并用 `MCPToolRegistry` 把绑定名反查回 `(server, 真实工具名)`。旧的通用元工具 `mcp_call_tool` 作为兜底保留——逐工具构造失败就退回它，`bind_tools` 也失败就退回裸模型。工具目录文本仍然注入 prompt，帮模型选工具。

**Q27 工具调用失败怎么办？**
> 异常不外抛，包成 `MCP 工具调用失败: …` 的 ToolMessage 回喂给模型，它可以改答或诚实说明，会话不中断。

**Q28 MCP 没配置或挂了会怎样？**
> 没配置时不绑工具、退回纯本地 RAG；配置解析异常一律返回空列表；长驻连接建不起来会**自动退回"按调用新建会话"的旧路径**，形成三层降级（逐工具 → 元工具 → 裸模型），所以工具层出问题**只损失能力、不损失可用性**。另外我把"有没有配置"和"连不连得上"拆开：`has_tools()` 看配置，新增的 `has_live_servers()` 看握手成功且列到工具，并写进每请求 trace，排查"模型为什么没调工具"一眼能分辨。

**Q29 为什么不直接调搜索 API，要用 MCP？**
> 直接写死就得为每个外部能力改代码，还要自己做工具发现和参数约定；接 MCP 之后加一个 server 只改 JSON 配置。代价是多了进程和协议开销。

**Q30 MCP 连接成本现在怎么控的？**
> 本轮已经改成**长驻连接**：`MCPServerConnection` 用 `AsyncExitStack` 持有 stdio 子进程与 `ClientSession`，启动时握手一次；`MCPConnectionPool` 跑在专属事件循环线程上，同步侧用 `run_coroutine_threadsafe(...).result()`、异步侧用 `await asyncio.wrap_future(...)` 跨 loop 调用。实测单次工具调用 **1.9 ms vs 旧路径 284.8 ms**，代价是启动一次性 554 ms。SDK 侧我确认过 `BaseSession` 有自增 request id 和后台接收循环，所以同一条连接上并发调用是安全的。

### E. 记忆与会话（7）

**Q31 记忆压缩怎么做的？**
> 写盘前跑三层：按用户发言切轮次、保留最近 3 轮；累计到 5 轮时把更旧的轮次交给轻量模型（`qwen3.8-flash`）做增量摘要；重建为"摘要 + 最近轮"后按 4000 token 预算从最旧轮开始删。

**Q32 为什么最近几轮不摘要？**
> 摘要是有损的，而追问和指代都依赖最近轮次的原话。所以短窗口保精度、长窗口保连续性、中间用摘要压缩。

**Q33 token 怎么算的？**
> 估算，`len(content)//2 + 6`，依据是中文 1 token 约等于 1.5 到 2 个汉字。目标是稳定控上限而不是精确计费；而且 Qwen 的 tokenizer 和 cl100k 不同源，用 tiktoken 反而会失真。

**Q34 摘要会不会越滚越大？**
> 两道闸：输出硬截到 1500 字，prompt 明写"在旧摘要基础上增量更新、不要简单重复"，并且只取最新一条摘要做基线。有专门的幂等单测断言"压两次体积不膨胀"。

**Q35 压缩会不会丢信息？**
> 会，是有损的：落盘的就已经是压缩后的，原始完整记录不保留。控制手段是最近轮保留原文、摘要要点化，并把预算裁剪下限锁在 1 轮——宁可超预算也不能把上下文裁到只剩摘要。

**Q36 内部摘要用户在界面看得到吗？**
> 看不到。摘要存成以 `[SESSION_SUMMARY]` 打头的 System 消息，API、Vue 前端和 Streamlit 三处都按这个前缀过滤——它对模型是长期记忆，对用户不是聊天内容。

**Q37 会话的置顶、重命名、搜索怎么实现？**
> 历史是每会话一个 JSON 文件，标题、置顶、更新时间放在 `.session_meta.json`，排序键是（置顶，最近活跃，ID）。自动标题只在用户没手动改名时写入，所以手动标题永不被覆盖；搜索是前端过滤标题。

### F. API、前端与部署（8）

**Q38 流式怎么实现的？是 token 级吗？**
> **现在是 token 级。** 链内部改成 async 生成器，`chain.astream()` 逐块产出，服务端不再切片、也不再工作线程。两个关键点：一是 `ChatTongyi.astream` 实测只出 1 个块（内部退化成 `ainvoke`），必须走 DashScope 的 OpenAI 兼容端点 `ChatOpenAI` 才有真增量——同一模型 qwen-max 实测 **1 块/TTFT 1164ms → 13 块/TTFT 378ms**；二是 LangChain 1.4 里 async 生成器**不能用同步 `.stream()`**，会直接抛异常，所以我给 Streamlit Demo 写了 `stream_sync` 同步桥。一次真实提问实测 **311 个内容帧、首帧 1523 ms**。

**Q39 为什么把 LangChain 调用放进 `asyncio.to_thread`？**
> 两个原因：链和 embedding 都是同步阻塞 I/O，直接在协程里跑会卡住事件循环；另外 MCP 客户端用 `asyncio.run`，在已运行的 loop 里调用会直接抛 `RuntimeError`。

**Q40 停止生成怎么做的？**
> 前端 `AbortController.abort()`，服务端生成器抛 `CancelledError`，记一条 `aborted=true` 的 trace 后 re-raise。**本轮语义变了**：因为生成器被丢弃，`RunnableWithMessageHistory` 的收尾不执行，**这一整轮问答都不会写入历史**——旧版是后台线程继续跑完并落全文，导致“UI 显示半截、刷新后变全文”。新语义磁盘与 UI 一致，代价是停止时已生成的部分文本不留痕。

**Q41 重新生成某一轮回答怎么定位？**
> 前端传可见下标，我先映射成磁盘真实下标（跳过内部摘要），再做四道校验、全部返回 409，其中包括"请求带的问题必须和磁盘那条一致"。执行时新建一次性临时会话，把目标问题之前的历史原样写进去跑链，完成后覆盖那条答案、删掉临时会话。

**Q42 为什么 `RagService` 放在 lifespan 里？**
> 构造它要连 Chroma、建 embedding 客户端、扫 MCP 配置，属于进程级昂贵对象，按请求 new 会让每个请求都付一次这个成本。挂 `app.state` 全进程只初始化一次。

**Q43 安全上做了什么？**
> `session_id` 会直接当文件名，所以用 `re.fullmatch(r"chat_[A-Za-z0-9_-]{1,120}")` 白名单校验防路径穿越；助手输出的 markdown 走 `marked` + `DOMPurify` 消毒才 `v-html`，用户消息只用插值；接口错误统一文案、细节只进日志。

**Q44 前端为什么手解 SSE 而不用 EventSource？**
> 因为请求是 POST，`EventSource` 只支持 GET。我用 `fetch` + `getReader()`，按 `\n\n` 切帧并**保留不完整的尾块**等下一段拼上，解码必须带 `stream:true`，否则一个中文字被字节边界劈开就乱码。

**Q45 部署怎么做的？**
> Compose 两个容器：后端 `python:3.11-slim` 跑 uvicorn 暴露 8000；前端 multi-stage——node 构建 dist 再拷进 nginx 镜像暴露 8080，运行镜像不带 node_modules。`data/`、`chroma_db/`、`chat_history/`、`md5.text` bind mount 持久化，`mcp_servers.json` 只读挂载。

### G. 评测与口径（5 · 被问"效果/不足"时用这组）

**Q46 你怎么证明优化有效？**
> 三类证据：**63 个离线单测**（不依赖密钥与网络，含"chunk 不跨章""压缩幂等""精排异常降级""锁文件不算会话"这类断言）；`[MEMORY_COMPRESS]` 日志给出压缩前后 token 与轮次（如 569→155、保留 1 轮）；每请求一行 `RAG_TRACE` JSON 给链路指标（`evidence_chunks`/`expanded_chunks`/`reranked`/`rewritten`/`tool_rounds`/`latency_ms`）。所以我给的数字都是**行为回归和链路读数**，能当场复跑；质量这一层的量化我正在用标注集补，我不想在有数据之前报一个百分比。

**Q47 项目有什么不足？（只有被直接问到才答，且不列缺陷清单）**
> 一句转成计划：**"我下一步要做的是把它从'能跑'推到'可度量'——人工标 50–100 条 query 到应命中条号，跑 Recall@6 / MRR / nDCG，再做一张纯向量 / 纯 BM25 / RRF / +精排 / +邻条扩展的消融表，之后所有参数都用这张表来调。"**
> （规则：**不说"我没做 X"**，只说"我接下来做 X"。心里知道第 4 节那张表就行，不要背出来。）

**Q48 如果继续优化，先做什么？**
> 按性价比排：**① 建评测集与消融表**（用数据决定精排/扩展/改写的去留和参数）；② 知识库可运维——chunk 删除与按 source 增量重建、版本化 collection；③ 记忆层迁到 LangGraph（现在用的 `RunnableWithMessageHistory` 官方已指向 LangGraph 持久化）；④ 数据面扩到 PDF/DOCX，并给已废止条文打时效性标记——这是法律场景特有的问题；⑤ 把 transport 换成 streamable HTTP，让 MCP server 独立成服务做横向扩展。

**Q49 线上回答质量突然下降怎么排查？**
> 按链路切分：先看每请求一行的 `RAG_TRACE`——`evidence_chunks / expanded_chunks / reranked / rewritten / search_query / tool_rounds / mcp_live / latency_ms` 哪一段变了，就能把问题定位到入库、检索、生成还是工具；再用固定 query 跑 `preview_hybrid_recall` 人工核对命中的条文有没有变差。证据对了但答案差就查 prompt 和模型版本；工具调用失败最隐蔽，因为它的表现只是"答案里没提到"，所以 trace 里单独带了 `mcp_live` 和 `tool_rounds`。靠这些读数定位，不凭印象调 prompt。

**Q50 这个项目是你一个人做的吗？**
> 是，从文档解析、分块、召回、Agent、记忆压缩到 API、前端和部署都自己写，约 **6,840 行代码 / 38 个 Python 文件**（本轮结束时实测），演进过程全在 git log 里，可以按提交讲。

---

### H. 本轮升级（12 题，被问"你最近改了什么"就用这些）

**Q51 这一轮你改了什么？**
> 三层各动了：算法层加了 cross-encoder 精排、多轮查询改写、法条邻条扩展和超长条款/项二级切分；生成层把伪流式改成真 token 流式、MCP 工具从元工具升级成逐工具真实 schema、加了答案引用溯源；工程层做了 MCP 长驻连接池、会话存储原子写加锁、可选鉴权与限流、每请求结构化 trace，还有 GitHub Actions CI。单测从 14 个加到 **63 个**。

**Q52 精排怎么接进检索链路的？**
> `retrieve` 现在是：双路召回 → RRF 出 20 条候选 → 精排出 top6 → 邻条扩展。精排函数以依赖注入的方式传给检索服务（和向量化、全量拉库一样是 callable），所以单测里我可以塞一个假排序函数甚至一个抛异常的函数，验证顺序变化和降级。

**Q53 精排挂了会怎样？**
> 无密钥、超时、HTTP 错误、返回结构不认识——四种都 `return candidates[:top_n]`，也就是保持 RRF 顺序，只打一行 `[RERANK]` 日志。我特意让精排"只能变好或不变"，不能让它成为单点故障。另外 API 少返回的下标我会补在尾部，避免静默丢证据。

**Q54 邻条扩展是干什么的，为什么法律场景要做？**
> 命中的 chunk 常常只有"第二十五条"却没有紧跟的量刑款。分块时我已经写了 `article_no` 和 `chunk_article_end`，所以能在**不重新检索**的前提下，把同一 (source, chapter, section) 里相邻的 chunk 补进来。有 4000 字总预算，从命中块总字数起算、逐个邻居累加，装不下的那个跳过而非整体放弃；作用域键是 `(source, chapter, section)`，严格不跨节——跨节扩展比不扩更糟。补进来的块打 `metadata.expanded=True`，最终列表按条号重排而不是保持命中顺序。

**Q55 中文法条序号怎么比大小？**
> 写了 `cn_number_to_int`，"第二百十三条"→213，支持十/百/千与"零"占位，也吃阿拉伯数字。一开始我把"十"同时放进数字表和倍数表，结果"十二"解析成 2——是单测抓到的，修法是先判倍数再判数字。解析不出来的 chunk 不参与排序，绝不乱插。

**Q56 为什么要做款/项切分？**
> 之前有条 825 字的法条整块入库，超过 600 上限，等于给我一个 prompt 里的巨型证据。现在按行首的（一）（二）标记切，标记不足退到句号边界，两者都没有才硬切。同时给每条分片加 `article_piece / article_piece_total` 元数据，保证**分片仍标同一条号**，引用对齐不会错位。

**Q57 引用溯源怎么做到不打断流式？**
> 探针验证过一个技巧：往链的输入字典里塞一个可变 list 当 sink，`RunnableWithMessageHistory` 不会复制它，所以链结束后我在 API 层还能读到；而写入历史的仍然是拼接后的纯文本消息，溯源 JSON 不会污染下一轮上下文。抽取本身是纯文本对齐（答案里的"第X条" 匹配证据的条号区间），不调模型、零成本。

**Q58 为什么要自己写模型工厂？**
> 之前 `_build_chat_model`（生成侧）和 `_build_light_model`（记忆侧）各写一份同样的三级回退，容易漂移。现在收进 `core/llm_factory.py`：ChatOpenAI(compatible-mode) → init_chat_model(tongyi) → ChatTongyi，统一显式 temperature 和 thinking 开关。

**Q59 thinking 模型延迟高怎么办？**
> 实测 qwen3.8-max 思考开着时首内容 **10427 ms**，关掉 **808 ms**。对话式问答要响应感，所以默认关（`CHAT_ENABLE_THINKING=1` 可开），通过 `extra_body` 透传给 compatible-mode。这是个产品取舍，不是技术限制——要深度推理的法律分析我可以把它打开。

**Q60 会话存储为什么从直接写文件改成加锁写？**
> 旧实现是"全量读→压缩→覆盖写"，同会话并发写有竞态。现在 `_atomic_write` 用稳定的 `<path>.lock` 排他锁 + 临时文件 + `fsync` + `os.replace`。有个坑值得讲：锁文件命名成 `chat_xxx.lock`，**也是 `chat_` 开头**，所以会话列表必须显式排除 `.lock`/`.tmp`，否则前端冒幽灵会话——这条是单测逼出来的回归。

**Q61 鉴权是怎么设计的？**
> 刻意做成"不设环境变量就完全不生效"：只有 `API_AUTH_TOKEN` 存在才校验 Bearer 或 x-api-key，接受两种头，六个路由统一挂依赖。理由是这是本机单人项目，强制鉴权会让开发和演示都变摩擦——**这是设计取舍，不是我忘了加**。限流用进程内令牌桶（5 rps / 突发 10），`/chat` 和 `/upload` 都挂。
> 被追问"能上线吗"时补一句："要公网部署我会把它换成网关层鉴权 + Redis 限流 + 用户体系"（这是**下一步**，不是缺陷）。
> 🔇 自用两条别主动说：① 前端 fetch 目前都不带令牌头，真设了 `API_AUTH_TOKEN` 网页会 401；② `session_id` 由客户端自由传，没有会话归属校验，所以它是共享密钥而不是身份认证。

**Q62 每请求 trace 里有什么，解决什么问题？**
> 一行 JSON：召回条数、扩展条数、是否精排、是否改写、改写后的检索式、工具轮次、MCP 是否活跃、问答字符数、耗时、是否被中止。以前只有散落的 print，回答"这一问到底慢在哪"只能靠猜。现在前端在 dev 模式能看到同样数据，排查链路问题时不用翻服务端日志。

---

## 4. 已知问题与技术债（自查表）

> **🔇 本节是自查用，不是台词。** 面试里**不主动念这张表**；它的作用是让我心里清楚哪句能吹到哪一步，以及被问到时不至于答不上来。
> 唯一可以主动讲的是 **4.0「本轮已修」**那一张——它讲的是"我能发现自己的问题并修掉、还有实测支撑"，属于能力证据（例如模型名 404、`ChatTongyi` 无真流式这两个只有真跑才会暴露的缺陷，是我自己扫出来的）。
> A 档/B 档留着不删的目的：万一面试官自己读到我代码里的某处，我要能接得住，而不是被他先指出。

### 4.0 本轮已修（有实测/单测支撑）

| 原编号 | 问题 | 现在的状态 | 怎么验证的 |
|---|---|---|---|
| A1 | SSE 是 32 字切片伪流式 | **已修**：链改 async 生成器 + 走 OpenAI 兼容端点；实测一次真实提问 **311 个内容帧、首帧 1523 ms**；同一模型对照 `ChatTongyi` 1 块/TTFT 1164ms → `ChatOpenAI` 13 块/TTFT 378ms | `test_api_stream`（帧数≥4）+ live curl |
| A2 | 每次 MCP 调用新起子进程 + `asyncio.run` | **已修**：长驻 `ClientSession` + 专属 loop 线程；实测单次调用 **1.9 ms vs 284.8 ms**，启动一次性 554 ms | `test_mcp_tool_schema` 真起 echo server |
| A4 | BM25 索引只看条数失效 | **已修**：`_corpus_fingerprint` = 条数 + 内容总字数 + 最新 create_time + 首尾键 | `test_retrieval_enhancements` 里"同条数改内容→索引重建" |
| A6 | `has_tools()` 只表示有配置 | **部分修**：新增 `has_live_servers()`（握手成功且列到工具），metrics 带 `mcp_live`；`has_tools()` 语义保留以维持旧行为 | `test_mcp_tool_schema` 的 start/live 断言 |
| A7 | 停止后 UI 与磁盘不一致 | **已修（语义变更）**：生成器被丢弃 → 本轮不写历史，磁盘与 UI 一致；代价是停止时该轮不留痕。旧实现是 worker 跑完落全文 | `test_api_stream` 覆盖 done/abort 分支 |
| A8 | 摘要里 `"\\n"` 字面量 | **已修**：4 处全部改成真换行 | 逐处替换 + 回归点写入手册 |
| A9 | 没设 temperature | **已修**：`llm_factory` 显式 0.2（`CHAT_TEMPERATURE`/`LIGHT_TEMPERATURE` 可覆盖） | 代码走查 |
| A13 | 历史文件全量覆盖写、无并发保护 | **已修**：`_atomic_write` 加 `.lock` 互斥 + 临时文件 + `fsync` + `os.replace` | `test_chunk_split_and_storage` 4 例 |
| B 档 | 无 reranker / 无 query rewrite | **已实现**：RRF→20→gte-rerank-v2→6；多轮改写只在检索侧生效。**但两者都没有基线证明"更好"** | 精排/降级 5 例 + 改写回退 1 例 |
| （新）| 分块对超长条不分割（825 字一块） | **已修**：款/项二级切分，实测 128→130 chunk、最大 600、超限 0 | `test_chunk_split_and_storage` 5 例 |
| （新）| 无鉴权、无限流、只有 print | **已加**：可选 Bearer/x-api-key 令牌（env 未设即关闭，行为兼容）、令牌桶 5rps/突发10、每请求一行 `RAG_TRACE` JSON + `event: trace` | `test_api_stream` 3 例 |
| （新）| **模型名硬编码且在本账号 404** | **已修**：`qwen3-max`/`qwen-turbo` 实测返回 404 "Model not exist"（账号 182 个模型里没有），默认改 `qwen3.8-max`/`qwen3.8-flash` 且全部 env 可覆盖；另发现思考模式把首内容拖到 10427 ms，默认关闭后 808 ms | 直连两种端点 + `GET /models` 实测 |
| （新）| MCP 依赖"先激活 venv"才可用 | **已修**：`python`→`sys.executable` 解析，未激活也能起 server | live 复现 + 单测断言 |

### A 档：代码里能看到的具体问题（升级前的记录）

A = 当时真实存在、面试官读代码能看出来；B = 设计上缺失。**每条都要能立刻说出改法**，这是区分"写过"和"读懂自己代码"的地方。已修项见上面 4.0。

| # | 问题 | 位置 | 影响 | 怎么答 / 改法 |
|---|---|---|---|---|
| A1 ✅已修 | SSE 是切片伪流式，非 token 级 | 旧 `api/main.py` 的 produce() 切片处（现已删） | TTFT 差，长答案体感慢 | 把 `_run_agent` 的模型调用换成 `await model.astream(...)` 并 `yield` 给外层；或在 `RunnableLambda` 里用 `streaming_callback` 透传。改造后前端不用动。 |
| A2 ✅已修 | 每次 MCP 调用新起子进程 + `asyncio.run` | `mcp_client.py:231,267` | 工具延迟按调用计；并发放大 | 长驻 `ClientSession`（启动时建、进程级复用），并把 MCP 调用改 async 沿链上传。 |
| A3 | `_doc_key` 用内建 `hash()`，跨进程不稳定 | `hybrid_retriever.py:15-27` | 单请求内正确；不能落盘/缓存；理论碰撞 | 换 `hashlib.md5(content[:120].encode()).hexdigest()`。 |
| A4 ✅已修 | BM25 失效只看条数 | `hybrid_retriever.py:72` | 同数量增删会读到旧索引（当前无删除接口，未暴露） | key 改成 `(count, max(create_time))` 或 collection version。 |
| A5 | `get_all_documents` 访问 Chroma 私有 `_collection`，且全量拉取 | `vector_store.py:31` | 版本耦合 + 内存/耗时随库增长 | 用公开 `get(where, limit, offset)` 分页；库大改独立倒排索引。 |
| A6 ✅已修 | `has_tools()` 等价于"有配置"，不代表 server 可用 | `tool_executor.py:14-15` | server 挂了仍走 tool_model，靠错误文本兜 | 启动时做一次 `list_tools` 健康检查并缓存可用性；失败则临时降级裸模型。 |
| A7 ✅已修 | 停止后前端不 reload，UI 与磁盘短暂不一致 | 旧实现：`App.vue` 的 AbortError 直接 return + `api/main.py` 的 worker 跑完 + `history_store.py` 链内落全量答案 | 用户看到截断答案，刷新后变完整 | abort 分支也调 `loadSessions()`；或服务端 cancelled 时只落已下发部分。 |
| A8 ✅已修 | 摘要 prompt、transcript 拼接与摘要消息用的是 `"\\n"` 字面量（转义反斜杠）而非真换行 | `history_store.py:76-83,90,115,229,251` | 提示词里出现可见的 `\n` 文本；可读性差，模型仍能理解 | 改成真 `\n`，并补断言"摘要消息不含字面 `\\n`"。见下方"诚实点"。 |
| A9 ✅已修 | `chat_model` 未显式设 temperature | `rag_service.py:224-233` | 走 provider 默认，法律场景偏发散 | 显式 `temperature=0.2`（答案稳定性），并在评测里固定。 |
| A10 | README 声明的 `frontend/nginx.conf` / `/api` 代理实际不存在 | `frontend/` 全目录 | 文档与实现不符 | 要么补 nginx.conf（含 `proxy_buffering off` 保 SSE），要么把 README 改成"CORS 直连 8000"。 |
| A11 | README 的 `SEARCH_API_KEY` 示例与实现不符 | `mcp_servers.json` / `web_search_mcp.py` | 小口径差 | 该 server 走 DuckDuckGo HTML，不需要 key；删掉误导字段或换真搜索 API。 |
| A12 | 遗留配置与函数仍在（`separators`/`chunk_overlap=150`/`max_spliter_char_number`/`similarity_threshold`/`retrieval_top_k`/`get_retriever`/`build_legal_chunk_metadata`） | `core/config.py:19-41`、`vector_store.py:16-20`、`legal_chunker.py:169-240` | 读代码的人以为主链路用固定分隔符切分 | 面试时先讲清"当前主链路只用 `chunk_size` 当 max_chars"，然后删或标注为 deprecated。 |
| A13 ✅已修 | `FileChatMessageHistory.add_messages` 全量读→压→覆盖写 | `history_store.py:281-298` | 长会话 O(n) 重写；并发同会话有写竞态 | 加文件锁或改 SQLite；本地单用户下可接受。 |
| A14 | DuckDuckGo HTML 正则解析脆弱 | `web_search_mcp.py:30-35` | 上游改版即返回空 | 换官方搜索 API + 结构化错误 + 缓存。 |
| A15 | 去重账本与库内容不对应：`md5.text` 只有 2 条哈希，而 Chroma 里有 3 个 source | `md5.text` + collection metadata 实测 | 说明 `md5.text` 不是权威记录（早期入库发生在去重之前，或手工清过），删库不会同步清账本 | 入库改为"先查 collection 是否已有该 source 的 chunk"，或把哈希写进 Chroma metadata；至少在文档里说明重建库要同时清 `md5.text`。 |

**关于 A8 的诚实点**（这条是我自己扫代码扫出来的，README 和现有单测都没覆盖，被问"你怎么自查代码质量"时可以拿它当例子）：单测 `test_summary_fallback_when_model_fails` 断言的是"摘要非空且不超过 `memory_summary_max_chars`"，它在当前写法下是绿的，所以**功能没坏**；我没有做过真实轻量模型调用来度量摘要质量，因此只能说"提示词可读性差、模型大概率仍能理解"，**不能声称已验证输出质量下降**。

### B 档：仍然存在的功能/工程缺口（🔇 自用复核，不念出来）

- **仍然无评测基线（头号缺口）**：本轮加了精排、查询改写、邻条扩展，但**没有一条能证明它们让答案更好**，只有"它在跑"的证据（trace 里 `evidence_chunks=9`、`reranked=true`）。没有自建 QA 集，没有 Recall@K / MRR / nDCG / Faithfulness。简历口径必须守住：写"实现了精排与混合召回"，不写"召回率提升 X%"。
- **新增能力各自带来开销**：邻条扩展每次要 `get_all_documents()` 全量拉库（与 BM25 失效判断共用一次全量读），170 条无所谓、万级必须换增量索引；精排多一次外部调用并依赖配额。
- **无 multi-query、无 HyDE**：仍是一问一检索。
- **会话元数据有残留**：`.session_meta.json` 里有 `chat_947a475dfc64` 这种无历史文件的孤儿条目（另有 `chat_4fc6a6cec604`、`chat_8647971bf837` 有文件无 meta）。不影响功能，但缺一次启动对账。
- **鉴权只是可选静态令牌**：`API_AUTH_TOKEN` 不设就全放行（为的是本机开发零摩擦）；没有用户体系、没有会话归属校验，**多用户隔离依然缺失**——session_id 由客户端自由传，任何人可读他人会话文件。这是 demo 与产品的真正分界线，被问到不要糊。
- **限流是进程内内存桶**：多 worker / 多容器不共享，真要限流得换 Redis。
- **无 PDF/DOCX 解析链路**：`pypdf`/`python-docx`/`openpyxl` 在 requirements 里但没接线；`/upload` 仍只接 UTF-8 TXT（415；本轮加了 20 MB 上限返回 413）。
- **前端零自动化测试**：Vitest 未装，Vue 改动只有 `npm run build` 的编译期校验加手工点击。
- **可观测性只升级了一半**：现在每请求一行 `RAG_TRACE` JSON（召回/扩展/精排/改写/工具轮次/耗时/是否中止），但仍是 stdout；`_print_debug_block`、`[MEMORY_COMPRESS]`、`[RERANK]`、`[MCP]` 各打各的，没有统一 logger 配置、没有 trace id、没有 token 用量统计。
- **无 chunk 删除/更新接口**：知识库只增不改；本轮分块规则变了也**没法重灌**（MD5 去重会挡），重建必须先清 `md5.text`——现存 170 条向量仍是旧切分产物。
- **鉴权只做了服务端那一半**：`require_token` 挂在六个路由上，但前端 `App.vue` 的 fetch **没有任何一个发 `Authorization`/`x-api-key`**——所以一旦真的设置 `API_AUTH_TOKEN`，Vue 页会全量 401，只有 curl 与 `/docs` 可用。补法是在 `apiBase` 旁加统一的 `authHeaders` 与 `request()` 封装；且要说清这只是**共享密钥**，放前端就必然暴露，不能当用户身份认证（我仍然没有用户体系与会话归属校验）。
- **无 lint / `.pre-commit`**：CI 只跑单测与前端构建。
- **LangChain 版本债**：`RunnableWithMessageHistory` 在 1.4 已标 deprecated（官方指向 LangGraph 持久化），启动时打 DeprecationWarning。迁移会重写记忆层，本轮没动。
- **引用溯源不落盘**：`sources` 只活在本轮生成结果里，刷新会话后没有引用条；要持久化得把引用写进消息 metadata。

---

## 5. 下一步（面试里"你打算怎么优化"的排序答案）

**本轮已经做掉的**（详见第 11 节）：真 token 流式、cross-encoder 精排、多轮查询改写、邻条扩展、超长条款/项二级切分、MCP 长驻连接、逐工具 schema、引用溯源、鉴权/限流/trace、原子写与锁、CI。
**这一节就是 Q47/Q48 的弹药库：被问"还打算做什么"时，从这里挑 2–3 条讲成计划**（讲计划是加分，讲缺陷是减分）。

按"效果提升 / 工作量"排序，每条都能说清动什么代码：

1. **建评测集（现在是唯一真正卡住我的）**：从 `data/` 人工标 50–100 条 query → 应命中条号，跑 Recall@6 / MRR / nDCG@10，并做一张消融表：纯向量 / 纯 BM25 / RRF / RRF+精排 / RRF+精排+邻条扩展。**没有这张表，我加的每一步"优化"都只是"实现了"，不是"有效"。**
2. **Rerank 调参与成本核算**：`rerank_candidate_k` 20/30/50 对精排后 top6 命中率的影响，以及一次精排的延迟与费用；如果基线显示没提升，我应该有勇气把它关掉。
3. **邻条扩展的边界**：现在固定前后各 1 条 + 4000 字预算；要做成"按引用密度决定是否扩展"，并解决它每次全量拉库的开销。
4. **把引用溯源持久化**：现在 `sources` 只在本次生成里，刷新就没了。做法是把引用列表写进消息 metadata 或单独存一份，前端在历史会话里也能展开引用条。
5. **迁移到 LangGraph**：`RunnableWithMessageHistory` 已 deprecated；同时能把"检索→改写→工具循环→压缩"显式建成状态图，加 checkpoint 与人工介入（HITL）。这是重写记忆层，风险和收益都要说。
6. **知识库可运维**：chunk 删除/重建接口（本轮分块规则变了却没法重灌，因为 MD5 去重会挡）、版本化 collection、按 source 的增量重建。
7. **多用户与安全**：用户体系 + 会话归属校验（现在 session_id 客户端自由传，任何人可读他人会话）、限流换 Redis、密钥走 KMS。
8. **数据面扩展**：接 PDF/DOCX（依赖已在 requirements 里）、法规时效性（已废止条文要打失效标记，这是我这个法律场景特有的问题）。


---

## 6. 简历表述口径（可用 / 不可用）

| ✅ 可以写（都有代码与实测支撑） | ❌ 不要写（一追问就穿） |
|---|---|
| 独立完成 Vue3 + FastAPI 前后端分离的本地 RAG 系统（含 Streamlit 调试台），约 6,840 行代码 / 38 个 Python 文件 | "生产级 / 高并发系统" |
| 设计法律文本结构化分块：以"条"为原子单位、编/章/节作用域内合并、**超长条按款项二级切分**、chunk 严格不跨章、11 字段层级元数据 | "自研分词器" |
| 实现向量 + BM25 混合召回与 RRF(k=60) 融合，并接入 cross-encoder 精排（gte-rerank-v2）与多轮查询改写 | "召回率提升 30%"（**没有基线，这是最容易被拆穿的数字**） |
| 把 SSE 从切片式伪流式改造为 **token 级流式**：同一模型对照 TTFT 1164 ms → 378 ms、单次回答 1 块 → 13 块 | "首 token 延迟降低 3 倍"（跨模型/跨网络对比不成立，只在同模型对照口径下说） |
| 实现 MCP **长驻连接池**（专属事件循环 + AsyncExitStack 持有 ClientSession），单次工具调用 284.8 ms → 1.9 ms；并把元工具升级为逐工具真实 JSON Schema | "MCP 生产级高可用方案" |
| 三层记忆压缩：滑窗 3 轮 / 轻量模型增量摘要 / 4000 token 预算裁剪，**6 例**单测覆盖触发、预算、兜底与幂等，另有 **4 例**覆盖原子写与锁文件 | "使用 tiktoken 精确计数"（是 `len/2 + 6` 估算） |
| 基于 function-calling 的工具循环（≤3 轮 + 强制收敛），配置缺失或连接失败自动降级 | "实现了标准 ReAct Agent" |
| 会话历史原子写 + 锁互斥、可选令牌鉴权、令牌桶限流、每请求结构化 trace（召回条数/精排/改写/工具轮次/耗时） | "完善的可观测性与告警体系" |
| **63 个离线单测**（不依赖密钥与网络）+ GitHub Actions CI（后端单测 + 覆盖率 + 前端构建） | "覆盖率 80%"（没测过覆盖率数字，只测了用例数） |
| 前端引用溯源：答案条号与证据区间对齐产出 `sources`，可展开原文预览；marked + DOMPurify 防 XSS | "支持多人协作与权限隔离"（**没有用户体系**） |

**口径纪律（这不是"要不要承认缺点"，而是"别给一个会被拆穿的数字"）**：所有性能数字只在括号给的对照条件下成立（同模型、同机器、同问题），跨条件不引用。
被追问"答案质量到底有没有变好"时的答法：**"行为回归我用 63 个离线单测锁住了，链路每请求都有 trace 读数；质量这一层我正在用标注集补量化，所以在有数据之前我不给百分比。"** —— 这句话不暴露缺陷，又守住了不编数的底线。


### 6.1 简历项目段 · 终稿（2026-10-28 按本轮升级后的代码重写）

> 与旧稿的差异：模型名不再写具体型号、"基于 Streamlit" 改为 Vue3+FastAPI 为主入口、补精排/邻条扩展/逐工具 schema/长驻连接/真流式/引用溯源/鉴权限流 trace/63 单测与 CI。所有数字均为当场实测。

**主推版（5 条，篇幅与原稿相当）**

```
法律智能问答助手｜RAG + Agent 大模型应用（全栈）｜独立设计与开发        2026.01 – 2026.10
项目描述：面向劳动法/教育法垂直领域自研 LLM + RAG + Agent 问答系统，覆盖结构化入库、混合召回、
工具调用、长对话记忆与前后端分离部署全链路；Vue3 + FastAPI 双端约 6,800 行代码、63 个离线单元
测试与 GitHub Actions CI，Docker Compose 一键部署。
结构化知识入库：针对法律文本设计按"编/章/节/条"的行级状态机解析与 Chunking 策略（452 个条单元
→ 130 个 chunk，上限 600 字、严格不跨章节、超长条按款/项二级切分），为每个 chunk 写入 11 项层级
元数据（含 article_no~chunk_article_end 条文覆盖区间），兼顾语义完整性与法条可定位性。
混合召回与精排：实现 Chroma 向量召回 + 字符级 BM25 双路召回（各 top20）与 RRF(k=60) 名次融合去重，
接入 cross-encoder 重排（gte-rerank-v2）将候选收敛至 top6，并基于条文元数据做同章节邻条扩展；
重排异常自动退回融合顺序，保证可用性优先于排序增益。
Agent 与 MCP 工具调用：基于 LangChain + Qwen 构建 Tool Calling Agent，多轮场景先由轻量模型改写
检索式；将 MCP inputSchema 动态转为 Pydantic 实现逐工具参数校验，并设计"逐工具 schema → 通用元
工具 → 无工具"三层降级；以专属事件循环 + AsyncExitStack 实现 MCP stdio 长驻连接池，消除每次调用
新建子进程与握手的开销（实测单次工具调用中位数 284.8ms → 1.9ms）。
长对话记忆与流式交互：设计"滑动窗口 + 轻量模型增量摘要 + Token Budget"三层压缩（保留最近 3 轮 /
5 轮触发 / 4000 token 预算），摘要对模型可见、对 UI 不可见，历史写入采用 flock 互斥 + 临时文件
原子替换；后端以 async 生成器实现真 token 级 SSE 流式（6 类事件含引用溯源与链路 trace），前端
手解 SSE 支持停止生成、按轮次重新生成与引用条文展开。
系统工程化：完成 FastAPI + Vue3 前后端分离（会话管理、知识库上传、DOMPurify 防 XSS、session_id
白名单防路径穿越、可选令牌鉴权与令牌桶限流、每请求结构化 trace），保留 Streamlit 作为算法调试台；
63 个单测覆盖分块不跨章、压缩幂等、降级路径与 SSE 帧序，全部离线可复跑。
技术栈：Python / LangChain / Qwen / FastAPI / Vue3 / Chroma / BM25 / RRF / Cross-Encoder Rerank
/ MCP / SSE / Docker / GitHub Actions
```

**精简版（版面紧张时用，3 条）**

```
法律智能问答助手｜RAG + Agent 大模型应用（全栈）｜独立设计与开发        2026.01 – 2026.10
项目描述：面向法律垂直领域自研 LLM + RAG + Agent 问答系统，Vue3 + FastAPI 前后端分离，覆盖结构化
入库、混合召回、工具调用、长对话记忆与流式交付全链路，约 6,800 行代码、63 个离线单测与 CI。
RAG 检索优化：设计按"编/章/节/条"的结构化 Chunking（超长条再按款/项二级切分、11 项层级元数据、
严格不跨章节）；Chroma + 字符级 BM25 双路 top20 经 RRF(k=60) 融合去重后由 cross-encoder 重排收敛
至 top6，并按条文元数据做同章节邻条扩展，重排异常自动退回融合顺序。
Agent 与工程化：LangChain + Qwen 的 Tool Calling Agent（≤3 轮 + 强制收敛），MCP inputSchema 动态
转 Pydantic 做逐工具参数校验并设计三层降级，stdio 长驻连接池消除每次调用新建子进程开销（实测单次
调用 284.8ms → 1.9ms）；"滑动窗口 + 增量摘要 + Token Budget"三层记忆压缩配合真 token 级 SSE 流式
与引用溯源，Docker Compose 交付。
技术栈：Python / LangChain / Qwen / FastAPI / Vue3 / Chroma / BM25 / RRF / Cross-Encoder / MCP / SSE / Docker
```

**专业技能第 1 条同步改（现在缺精排与流式）**

```
大模型应用：熟悉 Python、LangChain、RAG、Embedding、Agent、Tool Calling、MCP 等大模型应用开发技术；
掌握 Chroma 向量检索、BM25 混合召回、RRF 融合与 Cross-Encoder 重排、结构化文本分块、长对话上下文
管理、SSE token 级流式输出及引用溯源，具备 API 接入与智能问答系统全栈开发经验。
```

**简历数字的口头口径（被追问时用，别写进简历）**

| 简历写法 | 被追问时的完整口径 |
|---|---|
| "284.8ms → 1.9ms" | 本地不联网的 echo MCP server、各跑 6 次取中位数、**只含工具往返不含模型时间**；长驻的握手成本一次性落在启动（554 ms） |
| "63 个单测" | `Ran 63 tests / OK`，全部离线、不依赖密钥与网络；分布：memory 6 / metadata 6 / batching 2 / agent 流式 4 / API 8 / 检索增强 15 / 切分与存储 9 / MCP 与 schema 13 |
| "约 6,800 行" | 实测 6,840（Python 5,563 / 38 文件 + 前端 1,277），不含 venv/node_modules |
| "130 个 chunk / 11 项元数据" | 同一部刑法重新切分实测；库里现存 170 条向量仍是旧切分产物，重灌后为 172 |
| 精排 / 改写 / 扩展 | 只说"接入并生效、异常可降级"，**不给任何质量提升百分比**；被问质量就答"行为回归有单测、链路有 trace 读数，质量量化我在建标注集" |
| 模型名 | 简历不写具体型号，写 "Qwen（DashScope）"；被问再答账号内实测可用的型号名——旧稿的 `Qwen3-Max`/`Qwen-Turbo` 在本账号实测 404 `Model not exist`，写上去会被追问真实性 |

**两处要你确认**（属于你的事实，我不替你改）：
1. 时间 `2026.01 – 2026.05` → 我建议写 `2026.01 – 2026.10（持续迭代）`，因为精排/长驻/真流式是 10 月做的，写 5 月会被问"5 月就有 rerank 了？"
2. 角色 `核心开发` → 这是单人项目，写「独立设计与开发」更强也更好答辩；若投递的岗位偏好团队协作用词，就保留"核心开发"。


---

## 7. 可复跑证据（面试前自己先跑一遍）

```bash
# 0) 环境
source backend/.venv/bin/activate

# 1) 单测：预期 Ran 63 tests / OK（实测约 1.1s，全程不联网、不需要密钥）
cd backend && python -m unittest discover -s test -p "test_*.py" -v

# 2) 覆盖率（需要 pip install -r requirements-dev.txt）
python -m coverage run -m unittest discover -s test -p "test_*.py" && python -m coverage report

# 3) 分块真实统计（刑法 452 条 → 130 chunk，最大 600 字、超限 0，元数据 11 字段）
python -c "import sys;sys.path.insert(0,'.');\
from pathlib import Path;from core import config;\
from ingestion.legal_preprocess import preprocess_legal_text;\
from ingestion.legal_chunker import parse_legal_article_units, build_chunks_from_article_units as B;\
cl=preprocess_legal_text(Path(config.data_directory,'中华人民共和国刑法.txt').read_text('utf-8'));\
u=parse_legal_article_units(cl);c,m=B(u,config.chunk_size,config.chunk_overlap_articles);\
print(len(cl),len(u),len(c),max(map(len,c)),sum(1 for x in c if len(x)>config.chunk_size),len(m[0]))"

# 4) 库内向量数（实测 170；注意这是分块升级前灌进去的，重灌会变 172）
python -c "import chromadb;print(chromadb.PersistentClient(path='../chroma_db').get_collection('rag').count())"

# 5) 记忆压缩行为演示（看 [MEMORY_COMPRESS] 前后 token/轮次）
python test/validate_memory_compression.py

# 6) MCP 长驻连接 vs 旧的按调用新建（实测 1.9ms vs 284.8ms，用不联网的 echo server）
python -c "import sys,time,statistics;sys.path.insert(0,'.');\
from agent.mcp_client import MCPClientManager,MCPServerSpec;\
spec=MCPServerSpec.from_mapping({'name':'echo','command':'python','args':['test/echo_mcp_server.py']});\
print('interpreter ->',spec.command);m=MCPClientManager([spec]);m.start();\
ts=[ (lambda t0: (m.call_tool_sync('echo','echo',{'text':'hi'}), time.perf_counter()-t0)[1])(time.perf_counter()) for _ in range(6)];\
print('长驻每次 ms:',[round(x*1000,1) for x in ts]);m.shutdown()"

# 7) 起服务 + 手测真流式（数帧 + TTFT + sources/trace 事件）
uvicorn api.main:app --port 8000
curl -N -s -X POST localhost:8000/chat -H 'Content-Type: application/json' \
  -d '{"question":"试用期被辞退，用人单位需要支付经济补偿吗？"}' \
  | tee /tmp/sse.txt | grep -c '^data: {' ; grep -o 'event: [a-z]*' /tmp/sse.txt | sort -u

# 8) 鉴权与限流开关
API_AUTH_TOKEN=secret-123 uvicorn api.main:app --port 8000   # 不带令牌 → 401
curl -s -X POST localhost:8000/chat -H 'Authorization: Bearer secret-123' \
  -H 'Content-Type: application/json' -d '{"question":"x"}' -o /dev/null -w '%{http_code}\n'
```

**跑第 7 条时要注意**：`.env` 里的 `DASHSCOPE_BASE_URL` 决定能不能连通模型；本账号实测 **不存在 `qwen3-max` / `qwen-turbo`**（404 "Model not exist"），所以默认值已换成 `qwen3.8-max` / `qwen3.8-flash`。换账号时用 `CHAT_MODEL_NAME` / `LIGHT_MODEL_NAME` 覆盖即可，不必改代码。


---

## 8. 项目演进（`git log` 可读出的真实轨迹）

| 阶段 | 提交主题 | 我从中学到什么（面试可讲） |
|---|---|---|
| 1 | "学习文档预处理" → "学完了文本预处理、分块、向量化并持久化到 Chroma" | 起点是标准 RAG 教程路径 |
| 2 | 提示词改为劳动法/教育法 | 从通用 demo 收到具体领域 |
| 3 | "新增MCP功能：结合网页搜索回答问题" | 引入外部实时能力 |
| 4 | "混合搜索"（`b3d7976`） | 向量单路 → 向量+BM25+RRF，是分块元数据设计真正被用上的一刻 |
| 5 | "前端界面优化 / 加号按钮美化 / 前端页面支持上传法律txt" | Streamlit 阶段把产品细节补齐，上传合并进聊天页 |
| 6 | "Vue3 + FastAPI 前后端分离架构"（`a661328`）→"完善前端和大模型笔记" | 架构升级：单页调试工具 → 前后端分离产品形态；Streamlit 保留作算法 Demo |
| 7 | README + 面试笔记（`95e5c8c`） | 文档与代码同步，但已发现 A10/A11 两处口径差 |
| 8 | **本轮升级（未提交）**：算法层精排/改写/邻条扩展/款项切分，生成层真流式/逐工具 schema/引用溯源，工程层 MCP 长驻/原子写锁/鉴权限流/trace/CI | 从"能跑通"进入"能自证"：单测 14 → 63，且顺手修掉两个只有真跑才会暴露的缺陷（模型名 404、`ChatTongyi` 无真流式）。详见第 11 节 |

**讲述建议**：按"先跑通 → 再收领域 → 再补召回 → 再加工具 → 再换架构"这条线讲，比一上来报技术栈更有说服力，也解释了为什么仓库里同时有 Streamlit 和 Vue 两套前端。

---

## 9. 三分钟完整版（背诵）

> 这个项目我自己从文档解析写到部署。定位是劳动法/教育法本地 RAG 问答，FastAPI + Vue3 + Docker Compose，另留一个 Streamlit 调试页。
>
> **入库**这块是花最多心思的：法律文本不能按固定 token 切，所以我写了行级预处理（切目录、去重复法名、只保留首个法条起的正文，刑法从 59,859 字压到 58,101），再用状态机按"编/章/节/条"解析出 452 个条单元，在章节作用域内贪心合并成 130 个 chunk、上限 600 字、严格不跨章；本轮又补了超长条的**款/项二级切分**，把原来 825 字那块切到最长 600、超限 0。每个 chunk 带 11 个层级元数据。写库按 10 条一批绕开 DashScope 上限，整文做 MD5 去重，目前库里 170 个向量。这些结论都有单测和脚本能复现。
>
> **检索**是向量 top20 + BM25 top20 依次召回，BM25 用字符级分词避免中文分词歧义、索引常驻并按**内容指纹**失效，两路用 RRF(k=60) 融合出 20 条候选，再过 DashScope `gte-rerank-v2` 精排出 top6，最后按 `article_no/chunk_article_end` 做同章节**邻条扩展**。上一轮多轮对话还会先用轻量模型做一次查询改写（只影响检索式，不改用户原话）。我选 RRF 是因为两路分数量纲不可比，用名次免调权重；精排挂了会退回 RRF 顺序，不当单点故障。
>
> **生成**用 qwen3.8-max，system prompt 是"角色 + 四段输出结构 + 六条规则 + 本地证据 + 工具目录"，空证据时显式写"无相关参考资料"来压幻觉。工具侧走 MCP：MCP 的 `input_schema` 动态转成 pydantic，**逐工具真实 schema** 绑给模型，长驻 stdio 连接池复用会话；构造失败退回元工具、`bind_tools` 失败退回裸模型，三层降级。Agent 是 function-calling 循环、最多 3 轮再强制收敛，工具报错以文本回喂不中断会话。
>
> **记忆**在写盘时做三层压缩：按用户发言切轮次、保留最近 3 轮、≥5 轮把旧轮交给轻量模型增量摘要（≤1500 字，失败走截断兜底）、最后按 4000 token 预算删最旧轮但不低于 1 轮；摘要对模型可见、对 UI 不可见。写盘是 `.lock` 互斥 + 临时文件 + `os.replace` 的原子写。
>
> **前后端**是 SSE **token 级流式**（链本身是 async 生成器，`astream` 逐块成帧；前端手解 `data:` 并保留不完整尾块、`TextDecoder` 流模式防中文乱码），另有停止生成、复制原文、按下标重新生成（临时会话承载历史前缀 + 可见下标映射 + 问题一致性校验）、会话搜索/重命名/置顶/删除，**答案末尾的"第X条"会和证据区间对齐成可展开的引用溯源**，markdown 走 marked + DOMPurify 防 XSS，session_id 用正则白名单防路径穿越，接口侧是可选令牌鉴权 + 令牌桶限流 + 每请求一行结构化 trace。
>
> **下一步我很明确**（结尾用计划收，不用缺陷收）：**把这套链路从"能跑"推到"可度量"**——人工标 50–100 条 query 到应命中条号，跑 Recall@6 / MRR / nDCG，做纯向量 / 纯 BM25 / RRF / +精排 / +邻条扩展的消融表，之后所有参数都由这张表决定；再往后是知识库增量重建，以及把记忆层迁到 LangGraph。

---

## 10. 与 `大模型面试.md` 的分工

- 本文件（`RAG面试准备.md`）：**我的项目里到底有什么、在哪一行、为什么这么写、哪里不行**。用于"讲项目"和"被追问实现细节"。
- `大模型面试.md`：**通用原理与八股**，134 题（RRF 公式推导、BM25、Bi/Cross-Encoder、ReAct 定义、MCP 概念、Transformer、LoRA、FastAPI/SSE/Docker 概念题、高危口径题）。
- 配合用法：先在本文件第 3 节找到问题的代码锚点，再用 `大模型面试.md` 对应章节补理论口径。两边都写了"高危诚实题"（Q85 ReAct、Q86 Reranker、Q101/Q129 流式、Q88 如何证明有效），本文件第 4/6 节给出对应的工程事实支撑。

---

## 11. 本轮升级实测对照（"你最近改了什么"的唯一可信答案）

> 口径纪律：**下面每个数字都是本轮当场量到的**，右边给了复跑方式（第 7 节的 1/3/4/6/7 条命令）。跨条件的数字（如 TTFT）只在"同模型、同机器、同问题"的对照口径下成立，不许说成"提升 3 倍"。

### 11.1 改动规模

| 项 | 值 | 怎么得到 |
|---|---|---|
| 已跟踪文件改动 | 16 个文件，**+1,229 / −248** | `git diff --stat`（本轮结束时实测） |
| 新增文件 | **12 个**，合计 **1,303 行**：`core/llm_factory.py` 82、`generation/citations.py` 86、`retrieval/reranker.py` 141、`retrieval/neighbor_expansion.py` 146、5 个新测试文件（178/158/109/170/160）、`test/echo_mcp_server.py` 20、`.github/workflows/ci.yml` 51、`requirements-dev.txt` 2 | `wc -l` |
| 代码总量 | 4,620 → **6,840 行**（Python 5,563 / 38 文件 + 前端 1,277） | `wc -l`，不含 venv/node_modules |
| 单测 | 14 → **63 例，`Ran 63 tests in 1.082s / OK`**（全程不联网、无密钥） | 第 7 节命令 1 |

### 11.2 逐项 before → after

| # | 改动 | 位置 | 升级前 | 升级后（实测） |
|---|---|---|---|---|
| 1 | 真 token 流式 | `api/main.py:251-273`、`rag_service.py:340` | 同步链 + 工作线程 + 服务端 32 字切片；`ChatTongyi.astream` 只出 **1 块 / TTFT 1164 ms** | async 生成器 + `astream` 直转；同一模型 `ChatOpenAI` **13 块 / TTFT 378 ms**；一次真实提问 **311 个内容帧、首帧 1523 ms、总 15.8 s** |
| 2 | cross-encoder 精排 | `retrieval/reranker.py`、`hybrid_retriever.py:128` | 无，RRF 直接出 top6 | RRF 出 20 → `gte-rerank-v2` 排 top6；**无基线证明更好**，只证明在跑与能降级 |
| 3 | 邻条扩展 | `retrieval/neighbor_expansion.py`、`hybrid_retriever.py:137` | 无 | 同 (source, chapter, section) 邻块补齐，4000 字预算，trace 里 `evidence_chunks=9` |
| 4 | BM25 失效判据 | `hybrid_retriever.py:50-61,90` | 只看文档条数 | 条数 + 内容总字数 + 最新 create_time + 首尾键，"同条数改内容"会重建（单测直接断言） |
| 5 | 超长条切分 | `legal_chunker.py:23`（`split_long_article`） | 刑法 128 chunk、**最长 825 字、1 个超限** | 130 chunk、**最长 600、超限 0、均长 441**；分片带 `article_piece/_total` |
| 6 | 元数据字段 | `legal_chunker.py:210-222` | 9 个 | **11 个** |
| 7 | 工具绑定 | `agent/tool_executor.py`、`mcp_client.py` | 一个通用元工具 `mcp_call_tool`，schema 靠 prompt 文本 | MCP `input_schema` → pydantic → 逐工具 `StructuredTool`（`mcp_<server>_<tool>`）+ `MCPToolRegistry` 反查；元工具与裸模型两级兜底 |
| 8 | MCP 连接 | `agent/mcp_client.py:213,291` | 每次 list/call 新起 stdio 子进程，**284.8 ms/次**（中位数） | 长驻池 + 专属 loop 线程，**1.9 ms/次**（中位数），启动一次性 554 ms；详见 **2.8** |
| 9 | 模型与参数 | `core/config.py:57-70`、`core/llm_factory.py` | 硬编码 `qwen3-max`/`qwen-turbo` → **实测 404 "Model not exist"**；无 temperature；thinking 默认开 | 默认 `qwen3.8-max`/`qwen3.8-flash` 且 env 可覆盖；temperature **0.2**；thinking 默认关（**首内容 10427 ms → 808 ms**） |
| 10 | 查询改写 | `rag_service.py:225` | 无 | 轻量模型按历史改写检索式，**只影响检索、不改用户原话**；失败退回原问题 |
| 11 | 引用溯源 | `generation/citations.py`、`api/main.py:282-283` | 无 | 答案"第X条" ↔ 证据 `article_no~chunk_article_end` 纯文本对齐 → `event: sources`，前端可展开原文 |
| 12 | 会话写盘 | `memory/history_store.py:27` | 全量读→压→覆盖写，无锁 | `.lock` 互斥 + 临时文件 + `fsync` + `os.replace`；`.lock/.tmp` 已从会话列表排除（否则冒幽灵会话） |
| 13 | 鉴权/限流/trace | `api/main.py:79-147` | 无 | 可选 Bearer/x-api-key（env 未设即完全关闭）；令牌桶 5 rps/突发 10；每请求一行 `RAG_TRACE` + `event: trace` |
| 14 | CI | `.github/workflows/ci.yml` | 无 | 后端 63 例单测 + 覆盖率上传 + 前端 `npm run build` |

### 11.3 本轮改出来的新语义（面试容易被追问"改了之后有什么不一样"）

- **停止生成**：旧版工作线程会把本轮跑完并落全文 → "UI 半截、刷新变全文"。新版生成器被丢弃，`RunnableWithMessageHistory` 的收尾不执行，**这一整轮不进历史**。磁盘与 UI 一致，代价是已生成的部分文本不留痕。
- **`RunnableLambda` + async 生成器只能 `.astream()`**：同步 `.stream()` 直接抛异常。所以 Streamlit Demo 走 `rag_service.stream_sync()` 同步桥（`asyncio.run` + 逐块收集），不是又一份流式实现。
- **模型名不是随便写的**：账号模型列表里真的没有 `qwen3-max`/`qwen-turbo`。教训是"配置默认值也要有实测支撑"。

### 11.4 MCP 长驻连接（讲解与索引）

完整机制在 **2.8**（`MCPServerConnection` 用 `AsyncExitStack` 持有 stdio 子进程与 `ClientSession`；`MCPConnectionPool` 跑在专属事件循环线程；同步侧 `run_coroutine_threadsafe(...).result()`、异步侧 `await asyncio.wrap_future(...)`；SDK 自增 request id + 后台接收循环保证并发安全；建连失败自动退回按调用新建）。**一句话数字：1.9 ms vs 284.8 ms，启动一次性 554 ms。**

### 11.5 我还没做 / 本轮副作用（🔇 自用清单，面试不主动说）

- **没有质量基线**：精排、改写、扩展都只有链路指标，没有 Recall@K / MRR / nDCG / 消融表 → 简历与口述都不许报百分比。
- **知识库仍是旧切分产物**：库里 170 条向量是分块升级前灌的；MD5 去重会挡住重灌，重建要先清 `md5.text`（清完后刑法 130 + 教育法 21 + 劳动法 21 = **172**）。
- **本轮改动尚未提交**（工作区状态：16 个已跟踪文件被改、12 个新文件未跟踪，另有 `chroma_db/chroma.sqlite3` 因运行被写入）。
- **覆盖率数字未知**：CI 会跑 coverage，本地未装 `requirements-dev.txt`，所以我只报"63 例全绿"，不报百分比。

---

## 12. 端到端职责与调用顺序（前端做什么、后端怎么分派、谁先谁后）

> 这节是"把整个项目逻辑讲清楚"的标准答案骨架。所有位置都是本轮结束时实测的行号。

### 12.1 职责边界表

| 层 | 负责 | **明确不负责** | 代码 |
|---|---|---|---|
| Vue3 前端 | 输入采集、会话列表 UI、SSE 手解与逐字渲染、滚动、复制、停止按钮、引用条展开、错误条文案 | 不做检索、不拼 prompt、不算 token、不管历史压缩、不判定要不要调工具；会话搜索是纯前端 `computed` 过滤 | `frontend/src/App.vue`（566 行），入口 `streamQuestion` `:154-240` |
| FastAPI | 路由、Pydantic 入参校验、`session_id` 白名单校验、鉴权与限流、SSE 封装、异常→`event: error`、生命周期单例 | 不含任何 RAG 业务逻辑：它只调 `rag_service.chain.astream(...)` 一个点 | `backend/api/main.py`（345 行），`/chat` `:207-322` |
| LangChain 链 | 把"检索→拼 prompt→模型→工具循环→收敛"编排成一个 async 生成器；并把历史读写挂上 | 不管 HTTP、不管编码/JSON | `generation/rag_service.py:93-109`（`_build_chain`）、`:340-425`（`_run_agent_stream`） |
| 检索层 | 混合召回、RRF、精排、邻条扩展、BM25 索引失效 | 不调模型、不写历史 | `retrieval/hybrid_retriever.py:115-141`、`reranker.py`、`neighbor_expansion.py` |
| 工具层 | MCP 长驻连接池、逐工具 schema、绑定名反查、异常吞成文本 | 不改答案文本 | `agent/mcp_client.py:213/291`、`agent/tool_executor.py` |
| 记忆层 | 轮次切分、滑窗、增量摘要、token 预算、原子写 + 锁 | 不参与本次生成（只在写盘时生效） | `memory/history_store.py:188-287`、`:27-50` |
| 入库层 | 预处理、结构化分块、MD5 去重、分批写 Chroma | 与问答链路完全解耦 | `ingestion/ingest_service.py:60-95` |

**一句话切分**：前端只管"呈现与输入"，FastAPI 只管"进出与治理"，业务全在 `RagService` 的链里，链再往下分给检索/工具/记忆三个独立模块。

### 12.2 一次提问的完整时序（前端 → 后端 → 分派 → 回流）

| 步 | 发生什么 | 位置 |
|---|---|---|
| 1 | 用户回车，`send()` 取出并清空输入框，转给 `streamQuestion(text)` | `App.vue:147-152` |
| 2 | 前端**乐观 push** 两条消息（user + 空 assistant），把空 assistant 的**对象引用**存进局部 `answer`；置 `busy`，建 `AbortController` | `App.vue:159-173` |
| 3 | `fetch(POST /chat)`，body `{question, session_id, regenerate_message_index?}`，带 `signal` | `App.vue:176-187` |
| 4 | CORS 放行（`CORS_ORIGINS` 默认 5173）→ Pydantic 校验 → `question` 空则 422 | `main.py:54-62`、`:65-68`、`:209-211` |
| 5 | `session_id` 为空则服务端生成 `chat_{uuid[:12]}`，再走 `re.fullmatch` 白名单（它直接当文件名，防路径穿越） | `main.py:212-213` |
| 6 | `require_token`（未设 env 即直通）→ `TokenBucket` 限速 5rps/突发 10，超了 429 | `main.py:79-124`（桶 79-105、`require_token` 107-117、限速依赖 119-124） |
| 7 | 若是重新生成：把前端可见下标映射成磁盘真实下标（跳过内部摘要），四道校验不过一律 409；再建一次性临时会话 `regen_{uuid}`，只写"目标问题之前"的历史且 `compress=False` | `main.py:218-249` |
| 8 | 从 `app.state` 取**进程级单例** `RagService`（lifespan 里初始化：连 Chroma、建 embedding、扫 MCP 配置并 `start()` 长驻握手） | `main.py:214`、`:41-48` |
| 9 | 返回 `StreamingResponse(media_type="text/event-stream", headers={Cache-Control: no-cache, X-Accel-Buffering: no})` | `main.py:318-322` |
| 10 | **SSE 首帧** `event: session` 把权威会话 id 发回，前端立刻更新 `activeId`（未 abort 才更新） | `main.py:258`、`App.vue:202-203` |
| 11 | API 层调 `rag_service.chain.astream({input, sources_sink, metrics_sink}, session_config)` | `main.py:261-267` |
| 12 | `RunnableWithMessageHistory` 先按 `configurable.session_id` 读历史，注入 `history` 键 | `rag_service.py:93-109` |
| 13 | **【检索第一步】查询改写**：轻量模型按历史把"它/那条"补全成自包含检索式；失败退回原问题（`rewritten=false`） | `rag_service.py:225-252` |
| 14 | **【检索第二步】双路依次召回**（顺序执行，不是并发）：Chroma `similarity_search` top20 → `_ensure_bm25` 比内容指纹决定复用还是重建 → BM25 `invoke` top20 | `hybrid_retriever.py:115-126`、`:90-108` |
| 15 | **【第三步】RRF 去重融合**：`Σ1/(60+rank)`，候选池放宽到 20 条 | `hybrid_retriever.py:28-47`、`:109-113` |
| 16 | **【第四步】cross-encoder 精排**取 top6；无密钥/超时/结构不认识 → 原样退回 RRF 顺序 | `:128-136`、`reranker.py:67-131` |
| 17 | **【第五步】邻条扩展**：用 `article_no/chunk_article_end` 在同 (source, chapter, section) 内补相邻 chunk，4000 字预算，严格不跨节 | `:137-141`、`rag_service.py:78-91`、`neighbor_expansion.py:87` |
| 18 | **拼 prompt**：system = 角色 + 四段输出结构 + 六条规则 + 编号证据（`[i] source/chapter/article` + rerank 分 + 原文片段）+ MCP 工具目录；空证据写"无相关参考资料" | `rag_service.py:185-223` |
| 19 | **模型选择**：`has_tools()` 真则用 `tool_model`（逐工具 schema 绑定），否则裸 `chat_model`；`messages = [system] + history + [human]` | `rag_service.py:355-361`、`:161-183` |
| 20 | **Agent 循环（≤3 轮）**：`_stream_round` 用 `model.astream()` 逐块产出 → 立刻 `yield` 给 API → API 直接转成 `data:{content}` 帧；累计块用于解析 `tool_calls` | `rag_service.py:327-338`、`:367-398`、`main.py:268-273` |
| 21 | **有 tool_calls 才继续**：`MCPToolRegistry` 反查 `(server, 真实工具名)` → `mcp_executor.aexecute` → 池子在专属事件循环线程上跑 `ClientSession.call_tool`（`run_coroutine_threadsafe`/`wrap_future` 跨 loop）→ 结果包成 `ToolMessage` 追加进 `messages` → 回到第 20 步；**异常被吃进工具文本**，会话不断 | `rag_service.py:306-325`、`tool_executor.py:53-66`（反查表）、`mcp_client.py:345-392` |
| 22 | 无 tool_calls → 该轮文本即最终答案；3 轮用尽则**强制再要一次纯文本**兜底 | `rag_service.py:377-398` |
| 23 | 收尾（顺序有讲究）：**先**在 `metrics_sink` 写链路指标、**再**在 `sources_sink` 写 `extract_citations(final_text, local_docs)`（纯文本对齐，不调模型） | `rag_service.py:403-423` |
| 24 | **写历史**（由 `RunnableWithMessageHistory` 触发，链结束后）：`add_messages` → 全量读 → `_compress_messages` 三层压缩 → `_atomic_write`（`.lock` + 临时文件 + `fsync` + `os.replace`）→ 更新 `updated_at` | `history_store.py:302-320`、`:188-287`、`:27-50`（`_atomic_write` 内的 `fsync`/`os.replace`） |
| 25 | API 层用 sink 里的溯源发 `event: sources`，用指标拼 trace（`session_id/regenerate/question_chars/answer_chars/latency_ms/aborted/search_query/rewritten/evidence_chunks/expanded_chunks/reranked/tool_rounds/mcp_live`），打一行 `RAG_TRACE` 后发 `event: trace`，最后 `event: done` | `main.py:275-296`、`:147-150`（`_trace` 落一行 `RAG_TRACE`） |
| 26 | 前端逐帧：`decoder.decode(value, {stream:true})` 防中文跨字节；按 `\n\n` 切块并 `pending = blocks.pop()` 保留不完整尾块；按事件名分派；每帧 `await scrollBottom()` | `App.vue:190-212` |
| 27 | 流结束后前端**先按位置备份 sources/trace**（后端历史不存这些），再 `loadSessions()` 用服务端数据覆盖本地数组并回填，避免引用条闪没；`finally` 复位 `busy/activeController` | `App.vue:213-239` |

**中止分支**（穿插在 20-27 之间任一时刻）：前端 `controller.abort()` → fetch 抛 `AbortError`，前端直接 return 保留已渲染文本（失败才回滚/`pop()`）→ 服务端生成器被丢弃 → `CancelledError` → 记 `aborted=true` 的 trace 后 re-raise → **因为收尾不执行，这一整轮问答不落盘**。`finally` 仍会删掉重新生成用的临时会话。

### 12.3 一次上传的时序（与问答链路解耦）

`uploadFile` 用 `FormData` 且**不写 Content-Type**（让浏览器带 boundary，`App.vue:282-300`）→ `/upload` 校验扩展名（非 `.txt` 415）、20 MB 上限（413）、`decode("utf-8-sig")` 兼容 BOM（`UnicodeDecodeError` 400）→ `KnowledgeBaseService.upload_by_str`：预处理 → MD5 命中直接 `[Repeat]` → 结构化解析与分块 → 按 10 条一批写 Chroma（DashScope 单批上限）→ 追加 `md5.text`（`ingest_service.py:64-95`）。**入库不碰 `RagService`**，只靠 BM25 内容指纹在下次检索时自动重建索引——这是两层解耦的关键设计。

### 12.4 三条"为什么这么切"的答案

1. **为什么业务不写在 FastAPI 里**：`/chat` 只做治理与封装，业务集中在 `RagService.chain`，所以 Streamlit Demo 能用**同一个链**（走 `stream_sync` 同步桥），单测也能直接驱动 `_run_agent_stream` 而不必起 HTTP。
2. **为什么溯源用可变 sink 而不是让链返回对象**：链的输出类型被流式约束成 `AsyncIterator[str]`，塞结构化 JSON 会打断文本流；`RunnableWithMessageHistory` 不复制输入字典里的 list，所以链结束后 API 层还能读到，而**写入历史的仍是拼接后的纯文本消息**，溯源不会污染下一轮上下文。
3. **为什么历史压缩只在写盘时做**：压缩是磁盘与上下文预算的事，本次生成已经拿到 `history` 了；放在写盘一侧让"读"和"治理"分开，也保证单测能单独验证压缩而不碰模型。

### 12.5 可开口三句（整条链路）

> 前端只负责呈现和输入：回车后乐观插入两条消息，用 `AbortController` 包住 `fetch(POST /chat)`，拿到的是 `text/event-stream`，我自己用 `getReader()` 按 `\n\n` 解帧、保留不完整尾块、解码带 `stream:true` 防中文被字节边界劈开。
>
> FastAPI 不含 RAG 逻辑，只做进出和治理：Pydantic 校验、`session_id` 正则白名单、可选令牌鉴权、令牌桶限流、SSE 首帧回权威会话 id、异常统一成 `event: error`，业务全交给 lifespan 里的进程级单例 `RagService`，链是一个 async 生成器，我在同一个事件循环上逐块转发，不再切片。
>
> 后端接到问题后的分派顺序是固定的：查询改写 → 双路召回（向量 20 + BM25 20）→ RRF 出 20 候选 → gte-rerank-v2 精排 top6 → 按条号做同章节邻条扩展 → 拼 system prompt 和工具目录 → function-calling 循环最多 3 轮，工具要调就走 MCP 长驻连接池、结果以 `ToolMessage` 回喂 → 无 tool_calls 或轮次用尽即收敛；同时用两个 sink 收链路指标和引用溯源，链结束后历史按三层压缩加锁原子写盘，最后把 `sources`、`trace`、`done` 三个事件补发给前端。

---


---

## 13. 三层追问库（按请求链路顺序 · 前端 → 交互 → 后端 → 算法 → 存储 → 口径）

> 用法：`>` 是**开口第一句**；`↳` 是被追问的第二句、第三句；🔇 是"对方自己看出来了我才接"的接招话术，绝不主动说。每条末尾是代码锚点。
> 这一节的顺序就是**一次请求真实走过的路**：用户在前端敲下回车之后发生什么 → 请求怎么跨过去 → 后端怎么接 → 怎么算 → 怎么存 → 怎么证明。面试按这个顺序讲最顺，因为每一层都能自然引出下一层。

### 13.1 前端显示与交互（10 组）

**F1 「前端到底负责什么？」**
> 只管呈现和输入：乐观插入消息、手解 SSE 逐字渲染、滚动、停止、复制、引用条展开、错误条文案。检索、拼 prompt、token 预算、历史压缩、要不要调工具——全不在前端。
> ↳ 追问「会话搜索为什么在前端」：会话量小、数据本来就在 `sessions` 里，用 `computed` 过滤标题就够了，不值得为它开一个后端搜索接口。
> ↳ 再追问「那你前端有没有业务判断」：有一处——重新生成前要先往前找最近的 user 文本（`previousQuestionFor`），因为按钮挂在回答气泡上，前端得自己知道"重答哪一问"。
> 锚点：`frontend/src/App.vue:28-34`（visibleSessions）、`:246-251`、`:154-240`

**F2 「逐字渲染怎么做到的？会不会每帧重建整个列表？」**
> 不会。首发时我 push 两条消息，把**空 assistant 的对象引用**存进局部 `answer`，之后 `answer.content +=` 直接改那个响应式对象——Vue 只 patch 那一个气泡，不需要每条 splice 或整表重算 key。
> ↳ 追问「为什么不 splice」：splice 会换掉数组元素引用、触发整段 diff；改对象属性是最小的更新单元。
> ↳ 再追问「每帧都跑 markdown 解析不贵吗」：是每帧都跑（模板里 `renderMarkdown(message.content || ...)`），但 DOMPurify + marked 对这个长度是毫秒级，换来的是"边流边有格式"。同一仓库里的 Streamlit Demo 我故意用了另一种做法：先逐字显示纯文本、流结束后再渲染 markdown 气泡，原因写在注释里——`###` 这类结构边流边渲染会「先蹦出来」很跳（`streamlit_chat.py:950-955`）。两套取舍我都能讲，Vue 这边选每帧渲染是因为气泡宽度更稳。
> 锚点：`App.vue:159-173`（引用）、`:442-462`（v-html 每帧渲染）

**F3 「空气泡期显示什么？」**
> 最后一条 assistant 且 `busy` 时，内容是占位文案"正在分析…"，所以首帧到达前气泡不是空白，也不会有闪烁的骨架屏。
> 锚点：`App.vue:455-460`

**F4 「XSS 怎么防？」**（高频，必须一句到位）
> 助手输出走 `DOMPurify.sanitize(marked.parse(text))` 才 `v-html`；用户消息只用 `{{ }}` 插值不产 HTML。
> ↳ 追问「不防会怎样」：模型输出可能夹 `<img onerror=...>`——这是间接 prompt injection 打到 XSS 的完整链路，`marked` 直出 `v-html` 就是存储型 XSS，DOMPurify 是这一层唯一防线。
> ↳ 再追问「那 markdown 里的链接呢」：DOMPurify 保留 `<a>` 但会剥掉事件属性和危险协议；我 ALLOWED_TAGS 没放开，宁可少样式。
> 锚点：`App.vue:302-304`、`:446-448`（用户插值）

**F5 「引用条和 trace 行的显示策略？」**
> 引用条**默认折叠**——展开才是一条条 `第X条 + 来源 + 原文预览`，自动补齐的邻居多一个"相邻条文自动补齐"标签，不抢正文注意力。trace 行只在 `import.meta.env.DEV` 下渲染，正式界面完全无感。
> ↳ 追问「刷新后引用条还在吗」：同一页内在；跨刷新没有，因为 `sources/trace` 不属于历史消息。流结束后我先按位置备份再 `loadSessions()` 回填，否则引用条会闪一下消失。
> 锚点：`App.vue:22`、`:463-470`、`:213-230`

**F6 「停止按钮怎么设计？」**
> 发送按钮在 `busy` 时切成停止，`@click="busy ? stopGeneration() : send()"`，`stopGeneration` 只调 `controller.abort()`。前端 `AbortError` 分支**直接 return，保留已渲染文本**，不清空气泡；只有"请求本身失败"才回滚旧答案或 `pop()`。
> ↳ 追问「用户以为后端还有半截存着怎么办」：后端这一整轮不落盘，所以刷新后就是没有——磁盘和 UI 一致，这点我特意改过语义（旧版工作线程会跑完并落全文，刷新后变长）。
> 锚点：`App.vue:552`、`:232-235`、`:242-244`

**F7 「会话列表的交互细节？」**
> `newChat` 只清本地状态、**不请求后端**——空会话在第一次提问时由后端生成 id 再回传；`selectSession` 时如果正在流式会先 `stopGeneration()` 再切；重命名是行内 `input`，Enter 保存、Esc 取消、`@click.stop` 防冒泡切会话。
> ↳ 追问「删除当前会话呢」：走 REST 后 `newChat()`；所有失败都写进同一个 `error.value` 条，位置固定。
> 锚点：`App.vue:42-59`、`:356`、`:66-100`、`:122-140`

**F8 「复制按钮复制的是渲染结果吗？」**
> 不是，复制 **Markdown 原文**（`navigator.clipboard.writeText(text)`），因为用户要拿去别处贴的是可编辑文本；成功后该条按钮文案切"已复制"、1.5 秒复位。
> 锚点：`App.vue:269-281`

**F9 「上传文件为什么要用 FormData 而且不写 Content-Type？」**
> 字段是 `multipart/form-data`，boundary 由浏览器生成；我如果手写 `Content-Type` 就会丢掉 boundary 导致后端解析失败。所以只 `new FormData()` + `form.append('file', file)`。
> ↳ 追问「结果怎么反馈」：成功失败都写进同一个 `error.value` 条，不弹新组件；文件选择器是隐藏的 `<input type=file accept=".txt">`，由"+"按钮 JS 触发。
> 锚点：`App.vue:282-300`、`api/main.py:325-345`

**F10 「前端有什么你还没做的？」**（被问才答，且答成计划）
> 目前只有 `npm run build` 的编译期校验加手工点击，没有 Vitest 用例——下一步我给前端补两类测试：SSE 分帧解析（把 `getReader` mock 成固定字节流，断言中文不被劈开、尾块被保留）和停止/重生成的状态机。
> ↳ 追问「为什么不先做」：这个项目的风险集中在后端链路，我先把 63 个后端单测铺完。
> 🔇 同一口径的另一条：前端 fetch 都不发令牌头，所以真设了 `API_AUTH_TOKEN` 网页会 401——被问到就答"补法是 `apiBase` 旁加统一 `authHeaders` 和 `request()` 封装"。

### 13.2 前后端交互契约（10 组）

**C1 「为什么不用 EventSource？」**
> 它是 GET，我的 `/chat` 是 POST 带 body，还要挂 `AbortController` 的 `signal`。所以 `fetch + response.body.getReader()` 手解 SSE。
> ↳ 追问「那自动重连你不要吗」：EventSource 的重连对问答场景是负担（会重复发问），我宁可由用户手动重发。

**C2 「SSE 有哪几类事件？」**
> 6 类：`session`（首帧回权威会话 id）、无名 `data`（文本增量）、`sources`（引用溯源）、`trace`（链路指标）、`error`、`done`。
> ↳ 追问「为什么不复用一种事件」：前端要按类型分派到不同状态（会话 id / 正文 / 引用 / 调试行），塞一种就得约定字段名，事件名更直白也更好定位。
> ↳ 再追问「error 之后还有 done 吗」：没有——异常分支只发 error 帧，靠流自然结束收尾，前端 `finally` 复位。这是我确认过的行为。
> 锚点：`api/main.py:258`、`:273`、`:283`、`:295-296`、`:311-313`

**C3 「手解 SSE 有哪些坑？」**
> 两个：`decoder.decode(value, {stream:true})` 必须带——网络 chunk 可能在任意字节处断开，把一个 3 字节中文字切两半，不带就出替换符；按 `\n\n` 切块后要 `pending = blocks.pop()` 保留不完整尾块，等下一段拼上。
> ↳ 追问「后端切片的时候会不会劈开汉字」：旧版后端按 Python **字符串**切 32 字，帧内不劈汉字，但传输层照样会在字节上断——两层要分清。现在后端不发切片，这个坑还在。
> ↳ 再追问「多帧合在一个 chunk 里呢」：`split('\n\n')` 一次全切出来逐个处理，尾块留 pending，所以合帧/拆帧都稳。
> 锚点：`App.vue:190-212`

**C4 「新会话的 id 谁生成、前端什么时候知道？」**
> 后端生成 `chat_{uuid4().hex[:12]}`，并用 **SSE 首帧** `event: session` 回传，所以刷新前就拿到权威 id，不需要二次请求；前端还判了 `!controller.signal.aborted` 才更新，避免用户已经点了停止还被改 activeId。
> ↳ 追问「前端为什么不自己生成」：id 直接当文件名，服务端生成才能保证字符集与白名单一致。
> 锚点：`api/main.py:212`、`:258`、`App.vue:202-203`

**C5 「停止生成时两边各发生什么？」**
> `controller.abort()` → 生成器被丢弃 → 服务端 `CancelledError` → 补一条 `aborted=true` 的 trace 再 re-raise → 因为收尾不执行，**这一整轮问答不写历史**。`finally` 仍会删掉重新生成用的一次性临时会话。
> ↳ 追问「为什么不在取消时把已生成的部分落盘」：两种语义我都想过——落半截会把"用户没看完的答案"带进下一轮上下文；不落盘则重问一次就是干净的。我选后者，代价是已生成文本不留痕。
> ↳ 再追问「客户端断开你怎么感知的」：uvicorn 在客户端断开时终止 `StreamingResponse` 的生成器迭代，这就是 `CancelledError` 的来源，不是我另外写的检测逻辑。
> 锚点：`api/main.py:297-316`、`App.vue:232-235`

**C6 「重新生成时前端传的下标和磁盘对不上怎么办？」**
> 传的就是可见数组下标，服务端用 `visible_indexes` 映射成真实下标（只数 human/ai，跳过内部摘要），再做四道一致性校验，全返 409：越界→"目标回答已不存在"、目标不是 ai→"目标消息不是助手回答"、往前找不到 human→"找不到对应的问题"、问题文本不等→"问题与目标回答不匹配"。
> ↳ 追问「为什么要校验问题文本」：本地数组和磁盘压缩后可能错位，用原问题做锚能挡掉"点错行"这种静默错误。
> ↳ 再追问「为什么不返回 4xx 各给一个码」：语义统一是"你引用的状态已经不成立"，所以都是 409，前端只要显示 detail。
> 锚点：`api/main.py:221-241`、`App.vue:246-260`

**C7 「为什么选 SSE 而不是 WebSocket 或轮询？」**
> 单向流式、一次请求一条流、要过任意 HTTP 客户端——SSE 正好；WebSocket 要处理连接生命周期、心跳、重连，轮询会浪费生成端资源。加上新增 `sources/trace` 也只是多两个事件类型，协议不用改。
> 锚点：`api/main.py:318-322`（`StreamingResponse`）

**C8 「跨域怎么处理的？」**
> 基址走构建期变量 `VITE_API_BASE_URL`，默认 `http://localhost:8000`；Vite 没配 proxy，所以 dev 下 5173→8000 是**真跨域**，靠后端 `CORSMiddleware` 放行两个 5173 源，`CORS_ORIGINS` 可覆盖。
> ↳ 追问「生产是不是该用 nginx 反代」：可以但当前不是——nginx 只托管静态 dist，没有 `/api` 代理。所以把前端交给别人访问时，对方浏览器会去连它自己的 `localhost:8000`，必须显式配 base url。这是我讲部署时一定会说清的一条。
> ↳ 再追问「为什么 dev 不做 proxy 更省事」：那样 dev 和 prod 的路由形态不一致，SSE 的缓冲行为、跨域头都要在两个环境下分别验，我宁可统一成直连跨域。
> 锚点：`App.vue:6`、`frontend/vite.config.js:4`、`api/main.py:54-62`

**C9 「鉴权在链路的哪一层？」**
> HTTP 层：`require_token` 作为路由依赖挂在六个接口上，`API_AUTH_TOKEN` 未设就完全不校验（本机开发零摩擦），设了则接受 `Authorization: Bearer <token>` 或 `x-api-key`。业务层拿不到任何鉴权对象，也没有用户概念。
> ↳ 追问「为什么不放中间件」：六条路由都要挂、其余不要（`/health` 留给容器 healthcheck），用 `Depends` 比在中间件里维护路径白名单更清楚。
> 锚点：`api/main.py:107-116`、`:153-155`

**C10 「SSE 的响应头有什么讲究？」**
> `Cache-Control: no-cache` 防中间缓存攒流；`X-Accel-Buffering: no` 是给 nginx 这类代理的指令，不写它代理会等整段才发，流式等于废掉。
> ↳ 追问「`Content-Type` 呢」：`text/event-stream`，SSE 帧用 `\n\n` 分隔、`event:`/`data:` 前缀，我自己按这个约定解。
> 锚点：`api/main.py:318-322`

### 13.3 后端接收与治理（9 组）

**A1 「为什么 `RagService` 放在 lifespan 里？」**
> 构造它要连 Chroma、建 embedding 客户端、扫 MCP 配置并**握手起长驻连接**，是进程级昂贵对象；按请求 new 会让每个请求都付一次这个成本。挂 `app.state` 全进程一次，`yield` 之后调 `shutdown()` 释放子进程。
> ↳ 追问「lifespan 里还起了什么」：`KnowledgeBaseService`。它没有关闭逻辑——纯对象，没有外部资源要释放。
> ↳ 再追问「shutdown 失败会影响退出吗」：不会，`try/except` 只 `logger.warning`，容器 SIGTERM 不会被卡住。
> ↳ 再再追问「多 worker 会怎样」：每 worker 一套 MCP 子进程，这是我知道的成本点，所以要横向扩展我该把 server 独立成 streamable HTTP 服务。
> 锚点：`api/main.py:40-50`、`rag_service.py:49-76`、`mcp_client.py:396-412`

**A2 「入参校验放在哪一层？」**
> 两层：Pydantic 管字段边界（`question` 1..20000、`title` 1..80、`regenerate_message_index >= 0`），路由里再补语义校验（`question.strip()` 为空 → 422、`session_id` 正则白名单 → 422、会话不存在 → 404）。
> ↳ 追问「为什么 `session_id` 要单独校验」：它**直接当文件名**拼进 `chat_history/`，所以必须 `re.fullmatch(r"chat_[A-Za-z0-9_-]{1,120}")`，挡 `chat_../../etc/passwd` 这类路径穿越。
> 锚点：`api/main.py:65-72`、`:136-138`、`:209-213`

**A3 「鉴权怎么设计的？」**
> 刻意做成"不设 `API_AUTH_TOKEN` 就完全不生效"：设了才校验 `Authorization: Bearer <token>` 或 `x-api-key`，六个业务路由统一挂依赖。理由是这是本机单人项目，强制鉴权让开发和演示都变摩擦——**是取舍，不是忘了加**。
> ↳ 追问「两个头都传呢」：`authorization` 优先；我用 `removeprefix("Bearer ")`，所以**大小写敏感**，但没带前缀的整串我也当令牌用，直接扔 token 也能过。
> ↳ 再追问「`/health` 要不要令牌」：不要，也不限流——它要给容器 healthcheck 用。
> 🔇 接招（对方读代码才说）：① 比较不是恒定时间的；② 前端 fetch 都不发令牌头，真设了 token 网页会全量 401，补法是 `apiBase` 旁加统一 `authHeaders`；③ `session_id` 由客户端自由传、没有归属校验，所以这是**共享密钥**不是身份认证。被问"能上线吗"就答"换网关鉴权 + 用户体系 + Redis 限流"。
> 锚点：`api/main.py:107-116`、`:153-155`、`core/config.py:105`

**A4 「限流怎么实现的？」**
> 进程内令牌桶：`rate = max(0.1, 5)`、`capacity = max(1, 10)`，按 `time.monotonic` 流逝补令牌并封顶，不足 1 枚直接 False → 429；桶用 `threading.Lock` 保护，限速维度是 `request.client.host`。
> ↳ 追问「为什么按 host 不按用户」：没有用户体系，host 是我唯一能拿到的维度。
> ↳ 再追问「多 worker 共享吗」：不共享，`_buckets` 是进程内 dict；所以它的定位是"防手抖连点"，不是抗攻击，真要限流换 Redis。
> 🔇 接招：没处理 `X-Forwarded-For`（走代理时所有访客会被算成同一个来源），桶的 key 也不淘汰。
> 锚点：`api/main.py:79-97`、`:103-104`、`:119-124`、`core/config.py:106-108`

**A5 「链里抛异常，用户看到什么？」**
> 一个 `event: error` 帧，文案固定"回答生成失败，请检查服务配置后重试"，堆栈只进 logger；这一分支**不再补 done 帧**，前端靠流自然结束收尾。HTTP 层是另一套：4xx 各有中文 detail（422/415/413/400/401/409/429），只有 5xx 兜底成通用文案。
> ↳ 追问「为什么不给用户看具体错误」：具体原因往往是"密钥无效/Chroma 打不开"，暴露给终端用户没有决策价值，还泄漏实现；detail 只走日志。
> 锚点：`api/main.py:311-313`

**A6 「每请求 trace 解决什么？」**
> 以前只有散落的 print，回答"这一问慢在哪"只能猜。现在链结束后把指标拼成一行 `RAG_TRACE` JSON：`search_query / rewritten / evidence_chunks / expanded_chunks / reranked / tool_rounds / mcp_live / question_chars / answer_chars / latency_ms / aborted / regenerate`，同时经 `event: trace` 给前端。
> ↳ 追问「`mcp_live` 为什么单独一个字段」：它能一眼区分"没配 MCP"还是"配了但连不上"，这两个在答案里的表现都是"模型没调工具"。
> 锚点：`rag_service.py:403-424`、`api/main.py:285-296`、`:147-151`、`core/config.py:109`

**A7 「上传接口的校验链？」**
> 后缀必须 `.txt`（大小写不敏感，否则 415）→ 空字节 422 → 先整体 `read()` 再判 20 MB（413）→ `utf-8-sig` 解码（兼容带 BOM 的中文，失败 400）→ 交给 `asyncio.to_thread` 跑同步入库。业务结果 `[Repeat]`/`[Warn]` 是字符串返回，不是异常。
> ↳ 追问「为什么用 `to_thread`」：`upload_by_str` 里有 embedding 网络调用和 Chroma 写，都是同步阻塞，直接 await 会卡事件循环。
> ↳ 再追问「为什么不直接 async 化入库」：DashScope embedding 客户端是同步的，包一层 async 是假异步。
> 锚点：`api/main.py:325-345`、`ingestion/ingest_service.py:64-91`

**A8 「`GET /sessions` 一次把所有会话和消息都返回，不重吗？」**
> 重，但这是我的取舍：本地会话数是个位数，一次带回前端可以省掉"选中会话再拉一次消息"的往返和加载态。真正的成本在磁盘——每个会话都要 `json.load` 一遍。
> ↳ 追问「量大了怎么改」：拆成列表接口 + 单会话消息接口，或者把消息数/摘要放进一个轻量的 index 文件。
> 锚点：`api/main.py:158-180`、`history_store.py:445-468`

**A9 「容器里怎么知道后端 ready？」**
> `/health` 返回 `{"status":"ok"}`，是给 healthcheck 用的。但当前 compose 里**还没配 healthcheck**，`depends_on` 只保证启动顺序不保证 ready，所以首屏失败时我提示"请确认 FastAPI 已启动"。
> ↳ 追问「正确做法」：compose 加 `healthcheck: test: curl -f localhost:8000/health` + `depends_on: {backend: {condition: service_healthy}}`，或者前端对 `/sessions` 做指数退避重试。
> 锚点：`api/main.py:153-155`、`docker-compose.yml`、`App.vue`（`onMounted` 失败提示）

### 13.4 后端编排：链、模型、Agent 与工具（18 组）

**G1 「请求进后端之后，分派顺序是什么？」**（必考，练到能背）
> 校验与治理 → 从 `app.state` 取单例 → 链 `astream`：①读历史 ②查询改写 ③双路依次召回 ④RRF 去重融合出 20 候选 ⑤精排 top6 ⑥同章节邻条扩展 ⑦拼 system prompt 与工具目录 ⑧绑工具的模型最多 3 轮，要调工具就走长驻连接、结果以 `ToolMessage` 回喂 ⑨无 tool_calls 或轮次用尽即收敛 ⑩先写 metrics sink 再写 citations sink ⑪链结束后历史三层压缩加锁落盘 ⑫补发 `sources`/`trace`/`done`。
> ↳ 追问「为什么改写要在检索之前、且只影响检索」：多轮里的"那第二种情形呢"直接检索必然召不回；但改写结果不能当用户原话写进历史，否则下一轮指代会自我污染。
> 锚点：第 12.2 节 27 步、`rag_service.py:340-424`、`hybrid_retriever.py:115-141`

**G2 「你的 Agent 是 ReAct 吗？」**
> 不是。是 function-calling 工具循环：模型直接给 `tool_calls`，没有显式 Thought/Observation 文本协议，也没用 LangGraph。最多 3 轮，用尽后强制再要一次纯文本收敛。
> ↳ 追问「为什么不叫 ReAct」：ReAct 是把推理写成文本再正则解析动作；我这里工具调用由 provider 结构化返回，解析失败率低得多。
> 锚点：`rag_service.py:340-398`、`core/config.py:97`

**G3 「流式在链这一层怎么实现的？」**
> `_run_agent_stream` 是 async 生成器，`RunnableLambda` 包它，外面套 `RunnableWithMessageHistory`；API 层 `chain.astream(...)` 逐块转发，不切片、不起工作线程。
> ↳ 追问「LangChain 有什么坑」：async 生成器**不能同步 `.stream()`**，会抛 `Cannot stream a coroutine function synchronously`。Streamlit Demo 因此走我写的 `stream_sync`——独立线程 + 独立事件循环驱动 `astream`，用 `queue.Queue` 把块交回同步侧。
> ↳ 再追问「那溯源这种结构化数据怎么随流出来」：链的输出类型被流式约束成 `AsyncIterator[str]`，所以我塞了两个可变 sink 进输入字典；`RunnableWithMessageHistory` 不会复制它，链结束后 API 层还读得到，而写进历史的仍是拼接后的纯文本消息。
> 锚点：`rag_service.py:93-110`、`:112-158`、`api/main.py:261-273`

**G4 「模型构造为什么自己写工厂？」**
> 之前生成侧和记忆侧各写一份同样的三级回退，容易漂移。现在收进 `core/llm_factory.py`：`ChatOpenAI`(compatible-mode) → `init_chat_model(tongyi)` → `ChatTongyi`，统一显式 temperature 和 thinking 开关。
> ↳ 追问「为什么第一级必须是 ChatOpenAI」：实测只有它出真 token 增量——同一模型 qwen-max，`ChatTongyi.astream` 只出 **1 块/TTFT 1164ms**，`ChatOpenAI` 出 **13 块/TTFT 378ms**。
> ↳ 再追问「第三级没有 try？」：对，最后一级失败就直接抛，因为没有更低档可退——抛出后由 `event_stream` 的 except 兜成 error 帧。
> 锚点：`core/llm_factory.py:10-11`、`:29-35`、`:54-82`

**G5 「模型名是能配的还是一开始就写错？」**（我的自查能力证据，可主动讲）
> 我自己扫出来的坑：旧默认型号 `qwen3-max`/`qwen-turbo` 在本账号实测 404 `Model not exist`，`GET /models` 的 182 个模型里没这两个名字。我把模型名全部改成环境变量可覆盖，并用实测校正了默认值。教训是**配置默认值也需要实测支撑**。
> 锚点：`core/config.py:57-63`

**G6 「采样参数你调了吗？」**
> 显式设 0.2，对话和轻量模型两个独立开关（`CHAT_TEMPERATURE`/`LIGHT_TEMPERATURE`），理由是法律问答要可复现、不要发挥。
> ↳ 追问「扫过温度曲线吗」：还没做系统扫参，这是我评测集之后的动作。
> 锚点：`core/config.py:68-69`、`llm_factory.py:42-45`

**G7 「thinking 模型延迟高怎么办？」**
> 实测同一型号思考开着首内容 10427 ms、关掉 808 ms，所以默认关、`CHAT_ENABLE_THINKING=1` 能开，通过 `extra_body={"enable_thinking": ...}` 透传——这是 DashScope 专有参数，OpenAI 兼容端点不走顶层字段。
> ↳ 追问「什么时候你会开」：需要跨条适用的深度分析时开，因为那类问题用户能等。
> 锚点：`core/config.py:72-73`、`llm_factory.py:48-51`

**G8 「system prompt 什么结构？」**
> 五段：角色 → 【输出结构要求】四个 `###` 标题（⚖️ 初步判定 / 🔍 深度分析 / ⚠️ 风险预警与待核实点 / 📜 免责声明）→ 【规则】**六条** → 【本地检索证据】→ 【可用外部 MCP 工具】。证据每行是 `[i] source=… chapter=… article=…`，扩展块多"相邻条文自动补齐"，精排后带 `rerank=分数`，下一行接原文片段。
> ↳ 追问「为什么固定输出结构」：法律回答要可核对——先结论、再依据、再列待核实点，用户能逐条对法条；免责声明单列是这个领域的合规要求。
> 锚点：`rag_service.py:204-223`、`:185-203`

**G9 「检索为空你会怎样？」**
> 证据段写死"无相关参考资料"，不给空串——空串会让模型以为可以自由发挥，明确告知"没有证据"是成本最低的压幻觉手段；规则里还有一条"严格禁止编造法条、数据或外部查询结果"。
> ↳ 追问「它还是编了怎么办」：引用溯源会把答案点名的条号和证据区间做整数对齐，**没对上证据的条号不会进 `cited`**，前端能一眼看出哪些有据。这是我这套链路的真兜底。
> 锚点：`rag_service.py:186-187`、`:214-219`、`citations.py:43-86`

**G10 「工具的 schema 从哪来？」**
> MCP 的 `inputSchema` 用 `create_model` 动态转 pydantic，每工具一个 `StructuredTool`，工具名 `mcp_<server>_<tool>`；`MCPToolRegistry` 把绑定名反查回 `(server, 真实工具名)`。
> ↳ 追问「类型认不全怎么办」：映射表覆盖 string/integer/number/boolean/array/object，未知类型落 `Any`；没有 `properties` 就退成一个 `arguments: dict` 字段，保证还能调。
> ↳ 再追问「可选参数怎么处理」：`required` 之外的给 `default=None`，执行前把值为 None 的键过滤掉，不往 server 发一堆 null。
> ↳ 再追问「参数名也是中文怎么办」：`sanitize_name` 把非 `[A-Za-z0-9_]` 全替成 `_`（provider 拒中文和连字符），字段名和工具名走同一个函数；工具名截 64、模型名截 80，都显式 `[:N]`。
> 锚点：`tool_executor.py:11-18`、`:43-50`、`:53-66`、`:68-93`

**G11 「闭包那段代码有什么讲究？」**（值得主动讲的细节）
> `build_mcp_tools` 在 for 循环里定义 `_acall`，用**默认参数**把当轮的值绑死：`async def _acall(_server=server_name, _tool=real_tool, **kwargs)`。不这么写的话，所有工具的回调都会闭包到最后一个 server/tool——这是我写逐工具绑定时踩的坑。
> 锚点：`tool_executor.py:117-124`

**G12 「工具层出问题会拖垮对话吗？」**
> 三层降级：逐工具构造失败 → 退回通用元工具 `mcp_call_tool`；`bind_tools` 也失败 → 退回不带工具的裸模型；长驻连接起不来 → 退回"按调用新建会话"。工具出问题只损失能力，不损失可用性。
> ↳ 追问「为什么还留元工具」：它是零 schema 的兜底——我遇到过 schema 里 `properties` 缺失的 server，有元工具总比没工具。
> ↳ 再追问「降级怎么测」：单测里让 `create_model`/`bind_tools` 抛异常，断言退到下一级；MCP 侧真起一个不联网的 echo server。
> 锚点：`rag_service.py:161-183`、`tool_executor.py:85-93`、`test/test_mcp_tool_schema.py`

**G13 「工具调用抛异常，你怎么处理？」**
> 不外抛。包成 `MCP 工具调用失败: …` 的 `ToolMessage` 回喂模型，它可以改答或诚实说明，会话不中断；`call_id` 缺失时我补默认值，否则部分 provider 会报 ToolMessage 无 id。
> ↳ 追问「模型会不会反复重试同一个失败工具」：最多 3 轮上限，加上强制收敛，所以最坏情况是有界的时间，不是死循环。
> 锚点：`rag_service.py:268-276`、`:306-325`、`:384-398`

**G14 「MCP 长驻连接为什么要单独一个事件循环线程？」**
> `ClientSession` 和创建它的 loop 绑定，而调用方可能来自 FastAPI 的 loop、Streamlit 的主线程、或工作线程。所以池子在自己线程里 `run_forever`：同步侧 `asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)`，异步侧 `await asyncio.wrap_future(...)` 把 Future 转回调用方 loop 可 await 的对象。
> ↳ 追问「同一条 stdio 连接并发安全吗」：安全，前提是 SDK 给请求编号。我读了装的 `mcp 1.30.0`——`BaseSession` 有自增 `_request_id`、`_response_routers` 列表和后台 `_receive_loop` 按 id 派发响应（`shared/session.py:180-256`），所以多个 call 复用一条通道不会串。
> ↳ 再追问「连接挂了怎么办」：`_guarded_call` 失败会 `restart()` 重连再试一次，仍失败才交回上层降级成工具错误文本；超时 `MCP_CALL_TIMEOUT` 默认 30 秒。
> ↳ 再再追问「loop 线程怎么收尾」：`_run_loop` 的 finally 里取消剩余任务、跑完 gather 再关 loop；`shutdown()` **必须先 submit 完再置 `_dead`**，我一开始反了，协程从未被 await（`RuntimeWarning`），这是个真实 bug。
> 锚点：`mcp_client.py:291-345`、`:319-340`、`:353-364`、`:396-412`

**G15 「MCP 的配置从哪读？容器里踩过什么坑？」**
> 三种启用方式：`MCP_SERVER_CONFIG_PATH` → `MCP_SERVERS_JSON`（可以塞整段 JSON）→ 默认候选路径；结构上 `{"servers":[...]}`、单对象、裸 list 都能读，缺 `name`/`command` 的条目静默丢弃，解析异常一律返回空列表 → 自动退回纯本地 RAG。
> ↳ 追问「配置里写 `python` 依赖 PATH，容器里挂过吗」：真挂过，而且**是静默挂**——不激活 venv 时子进程用的是系统 python，`import mcp` 失败，整个 MCP 不可用但聊天照跑。现在 `_resolve_python_command` 把裸 `python/python3` 解析成当前 `sys.executable`，并把该目录前置进子进程 PATH（`MCP_RESOLVE_PYTHON=0` 可关）。
> 锚点：`mcp_client.py:14-27`、`:98-140`、`:426-433`

**G16 「1.9 ms vs 284.8 ms 怎么测的？」**
> 用一个不联网的 echo MCP server，长驻与旧的"按调用新建会话"各跑 6 次取中位数；长驻的握手成本一次性落在启动（实测 554 ms）。测的是纯工具往返，**不含模型时间**，所以只能说明连接开销降了，不能说端到端快了多少。
> 锚点：`test/echo_mcp_server.py`、第 7 节命令 6

**G17 「既然绑了 schema，为什么还把工具目录拼进 prompt？」**
> 两个作用：工具多时帮模型选（schema 里的 description 常被 provider 截断或弱化）；元工具兜底那条路上，模型必须知道 `server_name`/`tool_name` 该怎么填。目录文本有缓存，每请求只发现一次。
> 锚点：`rag_service.py:351-353`、`mcp_client.py:573`

**G18 「三轮用尽模型还在调工具怎么办？」**
> 我在循环外**强制再要一次纯文本**，保证一定有面向用户的输出；否则前端会收到一条空气泡。这轮不带工具选择压力，模型只能作答。
> 锚点：`rag_service.py:390-398`

### 13.5 检索算法设计（14 组）

**R1 「两路是并行的吗？」**
> 是"双路"但不是并发：`retrieve` 先 `get_vector_docs`，再 `_ensure_bm25` + BM25 `invoke`，同一协程顺序执行。两路耗时大头一个是 embedding 网络调用、一个是内存打分，并发收益小，我没为并行引入线程池和 Chroma 客户端线程安全的不确定性。
> ↳ 追问「真要提速怎么做」：query embedding 缓存/批量；真要并发就 `gather`，但得先把全量拉库换成一次共享快照。
> 锚点：`hybrid_retriever.py:115-121`

**R2 「两路结果怎么算同一个文档？」**（高频，三层都要能答）
> `_doc_key` = `source | chapter | article_no | chunk_article_end | hash(前120字)`，RRF 时按这个键累加名次分，所以同一块被两路各命中一次不会变成两条证据，而是分数相加、排名上挤。
> ↳ 追问「为什么不用 Chroma 的 id」：两路都拿不到。向量那路走 `as_retriever()`，只给我 `page_content` 和 `metadata`；BM25 那路我用 `_collection.get(include=["documents","metadatas"])`，**`include` 里根本没有 `ids`**。既然没有可比对的稳定标识，只能按内容 + 元数据自己造确定性键。
> ↳ 再追问「前四个元数据不够吗」：不够。款项切分之后一条的 3 个分片 `article_no` 和 `chunk_article_end` **完全相同**，只有正文不同——内容哈希那项就是为这种情况存在的；`source` 是防"刑法第一条"和"劳动法第一条"被当成一个。
> ↳ 再追问「内置 `hash()` 跨进程不稳定，你知道吗」：知道，CPython 有字符串哈希随机化。但这个键**只在单次 `retrieve()` 内部当字典 key 用**，不落盘、不进缓存、不跨请求，所以随机性不外溢；要做跨进程召回缓存，第一件事就是换成 `md5(...).hexdigest()`。
> 🔇 接招：同一列表内出现重复项时按位置各累加（不去重）；`doc_map` 后写覆盖，保留 BM25 那路的对象——两路内容同源所以无差别。另外 `rrf_fuse`/`_doc_key` 目前没有直接单测，只有讲道理；我打算补一个断言"同一 chunk 只出现一次且分数为 `1/(60+r1)+1/(60+r2)`"的用例。
> 锚点：`hybrid_retriever.py:15-26`、`:28-47`、`infra/vector_store.py:22-27`、`:29-37`

**R3 「为什么用名次不用分数？」**
> 量纲不可比：向量是余弦距离，BM25 是无界词频打分，加权求和必须先归一化再调权重，两个自由参数在 170 条小库上定不出来。RRF 只用名次，`k=60` 给头部名次做阻尼。
> ↳ 追问「`k=60` 什么含义」：`1/(k+rank)`，k 越大头部优势被压得越平——第 1 名和第 5 名的比从 0.83:0.50（k=0）变成 0.0164:0.0154（k=60），所以选 60 是让"两路都上榜"比"一路第一"更有决定性。
> ↳ 再追问「会不会两路都低名次的进不了前 6」：会，这正是 RRF 的性质，它偏好在两路都不错的候选；后面用 cross-encoder 精排纠这一层。
> 锚点：`hybrid_retriever.py:28-47`、`core/config.py:35-38`

**R4 「top_k 20/20、final 6 怎么定的？」**
> 20 给 RRF 足够的交叉投票样本，6 是 prompt 放得下又不稀释注意力；两者都是配置项，我按标注集继续调。
> ↳ 追问「精排开着时候候选池为什么变 20」：`_pool_size()` 里 `rerank_fn` 存在就取 `max(final_k, 20)`——精排需要"粗排多给、精排少留"才有意义。
> 锚点：`hybrid_retriever.py:109-113`、`core/config.py:44`

**R5 「中文怎么分词？为什么不装 jieba？」**
> 字符级：只丢空白、逐字成 token。不引额外依赖，也避免"故意杀人"被切错直接丢召回；代价是词表膨胀、`k1/b` 统计意义变弱。
> ↳ 追问「那 BM25 的 k1/b 还有意义吗」：有，只是语义变弱——现在更接近字符共现强度，我靠 RRF 把它当第二投票人，不当唯一排序器。
> ↳ 再追问「为什么不上 Elasticsearch/独立倒排」：170 条规模没必要；真到万级，索引层换实现只影响 `_ensure_bm25` 和 `get_all_documents` 两处，业务不动。
> 锚点：`hybrid_retriever.py:10-12`、`:90-107`

**R6 「BM25 索引什么时候重建？」**
> 按**内容指纹**：条数 + 内容总字数 + 最新 `create_time` + 首尾文档键，四个都不变才复用常驻索引。
> ↳ 追问「为什么不直接对全库算一个 hash」：那要遍历所有正文，而我本来就在拉全量文档，指纹必须比"算全库哈希"更便宜；条数+总字数+首尾键已经抓住"增删改"三类变动。
> ↳ 再追问「首尾键取的是 hash 尾巴，稳定吗」：只在进程内比较，重启后索引本来就是空的，所以不落盘、不影响正确性。
> 锚点：`hybrid_retriever.py:50-63`、`:90-107`

**R7 「多轮检索式改写怎么做的？」**
> 链一进来先 `_rewrite_query`：轻量模型按历史把"那第二种情形呢"补成可独立检索的问题，**只喂给 retriever，不改用户原话**——进 messages 的 HumanMessage 仍是原问题。
> ↳ 追问「为什么必须分开」：把改写结果当用户问题写进历史，下一轮指代会自我污染；改写失败只退回原问题，不会让这一问没有检索结果。
> ↳ 再追问「阈值和限制」：历史 ≥2 条消息才改写，取末尾 4 条、每条截 200 字，改写产物 prompt 里要求 ≤40 字，另有 120 字硬上限；失败打日志退回原问题。
> 锚点：`rag_service.py:225-252`、`:347-348`、`core/config.py:93-95`

**R8 「Bi-Encoder 和 Cross-Encoder 什么区别？」**
> Bi-Encoder 把 query 和 doc 各自编码成向量再算距离，能预计算、能召回；Cross-Encoder 把两者拼一起过一次模型，精度高但每个候选都要算一次，只能做重排。所以我用它排 20 条，不用它扫全库。
> 锚点：`retrieval/reranker.py:67-131`

**R9 「精排在链路里的哪一步？为什么扩展放后面？」**
> 双路召回 → RRF 出 20 候选 → **精排 top6** → 邻条扩展。扩展放精排之后是刻意的：精排该看原始命中块，扩展补进来的邻居没参与打分，放前面会污染排序。
> ↳ 追问「那扩展进来的块算分吗」：不算，它们打 `metadata.expanded=True`，prompt 行里带"相邻条文自动补齐"，模型和引用溯源都能区分。
> 锚点：`hybrid_retriever.py:126-141`、`neighbor_expansion.py:134`、`rag_service.py:195-201`

**R10 「精排请求体和响应解析讲讲？」**
> DashScope 原生 rerank 是嵌套结构：`model` 在顶层，`query`/`documents` 在 `input` 里，`top_n`/`return_documents` 在 `parameters` 里；我送的 `top_n` 是候选数、最后自己截 `final_k`。
> ↳ 追问「响应形状不同怎么兜」：兼容 `output.results` 和顶层 `results` 两种；分数优先 `relevance_score`、退到 `score`；下标越界丢弃；**API 少返回的下标补在尾部**，绝不静默丢证据；分数写进 `metadata.rerank_score`（保留 6 位）。
> ↳ 再追问「端点怎么拼」：优先 `DASHSCOPE_RERANK_URL`，否则从 `DASHSCOPE_BASE_URL` 取 scheme+netloc 拼固定 path——因为 rerank 不在 compatible-mode 路径下。
> 锚点：`reranker.py:25-34`、`:37-64`、`:84-88`、`:119-126`

**R11 「精排挂了会不会让回答变差？」**
> 四类失败——候选≤1、没有 API Key、HTTP/JSON 异常、返回不可解析——全部返回原始候选顺序，只打一行日志，超时 10 秒。所以精排只可能变好或不变，不是单点故障。
> ↳ 追问「怎么测」：单测里塞一个抛异常的假 rerank 函数和一个打乱顺序的假函数，分别断言"退回 RRF 顺序"和"顺序真的变了"，全程不联网。
> ↳ 再追问「为什么不整体中止扩展」：精排失败只是没重排，扩展照样能做——两层是独立的降级。
> 锚点：`reranker.py:76-82`、`:101-107`、`test/test_retrieval_enhancements.py:82-120`

**R12 「邻条扩展为什么值得做？」**
> 命中的 chunk 常常只有"第二十五条"却没有紧跟的量刑款；分块时我已经写了 `article_no` 和 `chunk_article_end`，所以能在**不重新检索、不调模型**的前提下把同作用域相邻 chunk 补进来。
> ↳ 追问「会不会越扩越差」：三重限制——作用域键 `(source, chapter, section)` 保证不跨节；4000 字预算从命中块总字数起算、逐个邻居累加，装不下的那个跳过而不是整体放弃；身份判定用 `(source, article_no, chunk_article_end, len(正文))`，不会把自己或同一块补两次。
> ↳ 再追问「为什么按条号重排而不是保持命中顺序」：法条阅读顺序比"谁先命中"更利于模型引用，命中信息已经体现在精排分数里了。
> 锚点：`neighbor_expansion.py:61-73`、`:87-146`、`core/config.py:49-51`

**R13 「中文法条序号怎么比大小？」**
> `cn_number_to_int` 支持阿拉伯数字与中文数字（含十/百/千倍数、"零"占位），"第二百十三条"→213；表外字符（"万""两"、字母）立即返回 None，解析不出的 chunk 不参与排序、被排到尾部，绝不乱插。
> ↳ 追问「有什么印象深的 bug」：我一开始把"十"同时放进数字表和倍数表，"十二"解析成 2——单测抓到的。查表必须**先判倍数再判数字**，否则倍数分支被短路。
> 锚点：`neighbor_expansion.py:26-52`、`test/test_retrieval_enhancements.py:38`

**R14 「引用溯源怎么算的？」**
> 不调模型，纯文本对齐：正则从答案抽"第X条"（先去 markdown 噪声），按出现顺序去重并保留原写法；每条 token 转成整数，和证据 chunk 的 `article_no ~ chunk_article_end` 区间做覆盖判断（上下界乱序会自动纠正），一个 token 只配**第一个未占用**的证据块。
> ↳ 追问「`cited` 和 `references` 区别」：`cited` 是答案点名且对上证据的引用条目（带 `preview` 截 80 字、`expanded`、`evidence_index`）；`references` 是全部进 prompt 的证据清单，每项带一个 `cited` 布尔标志表示是否被点名。
> ↳ 再追问「为什么一个 token 只配一个块」：否则会重复引用同一证据；跳过已占用的块能让多条各归其位。
> 锚点：`citations.py:15-40`、`:43-86`

### 13.6 分块与入库（8 组）

**K1 「为什么不用固定长度 / `RecursiveCharacterTextSplitter`？」**
> 法条是最小语义单位，"第二款"离开"第X条"就没意义，固定字符数会把一条切两半、还会把两条不同罪名拼一起。所以以"条"为原子单位，在编/章/节作用域内贪心合并到 600 字上限。
> ↳ 追问「600 怎么来的」：prompt 体积和覆盖条数的平衡点——实测平均 441 字、一个 chunk 通常装 3–8 条，top6 证据能覆盖 20 多条。
> ↳ 再追问「为什么不按"款"切」：款不能独立成立，所以保留整条，只在单条超限时才往款/项降一层。
> 锚点：`ingestion/legal_chunker.py:149-230`、`legal_preprocess.py:21-95`

**K2 「贪心合并怎么保证 chunk 不跨章？」**
> 不是边切边判断，而是**先按 `(chapter, section)` 分组**再在组内合并，跨章在结构上就发生不了。单测里"chunk 不跨章"是直接断言。
> ↳ 追问「章节识别错了怎么办」：行级状态机里遇到"编"会清空章/节快照、遇到"章"清空节，快照永远是当前条生效的层级；解析不出层级的条目落进 `__UNKNOWN_CHAPTER__`，不污染别的章。
> 锚点：`legal_chunker.py:163-172`、`:85-146`

**K3 「一条法条本身就超 600 字怎么办？」**
> 三级降切：先找行首的（一）（二）/`(1)`/`1.` 项标记切，标记不够退到句号边界，两者都没有才按上限硬切。分片靠 `article_piece / article_piece_total` 关联，条号不变。
> ↳ 追问「`article_piece` 从 0 还是 1」：从 1，`total` 是分片总数，这样 prompt 里"第 2/3 片"人眼可读。
> ↳ 再追问「第二片丢了条标题，模型怎么知道是第几条」：片本身可能不含标题行，但每片 metadata 都写回同一个 `article_no`，进 prompt 时我在行首打 `[i] source=… article=…`——条号跟着证据走，不依赖正文。
> 锚点：`legal_chunker.py:23-71`、`:218-222`、`rag_service.py:195-201`

**K4 「为什么 `chunk_overlap` 设 0？」**
> 法条自包含，重叠会把同一条复制进两个 chunk，直接污染 BM25 词频和 RRF 的去重键。要串上下文我用元数据区间（`article_no ~ chunk_article_end`）做邻条扩展，而不是靠文本重叠。
> ↳ 追问「重叠不是能提升召回吗」：对连续叙事文档是；对条文编号是负收益，重叠块会被当成另一条证据。
> 锚点：`core/config.py:19-21`、`retrieval/neighbor_expansion.py:87-146`

**K5 「chunk 有没有稳定唯一 id？」**
> 现在没有——写库时我没传 `ids`，由 Chroma 自动生成，两路召回对象里都拿不到它，所以我用元数据 + 内容哈希造了融合用的键（见 R2）。
> ↳ 追问「为什么不传 ids」：可以做，`md5(source+article_no+article_piece)` 就是天然确定性 uid；我把它排在"知识库可运维"那一步，因为它同时解决 chunk 删除和增量重建。
> 🔇 接招：如果他指出"没 uid 你没法删 chunk"——对，全仓没有 `chroma.delete` 调用，这是我下一步②的内容。
> 锚点：`ingestion/ingest_service.py:12-22`、`:84-89`

**K6 「MD5 去重是对哪段文本算的？」**
> 对**预处理之后**的文本算，所以同一份文件多个空格、BOM 差异不会重复入库。
> ↳ 追问「同一条文改一个字呢」：整文 MD5 会变，会当新内容再灌一遍——我的去重是**文档级**，不是 chunk 级。
> 🔇 接招：`check_md5` 与 `save_md5` 之间没有并发保护，而 `/upload` 用线程池跑，理论上同一内容并发提交会双写；账本本身是每行一条十六进制摘要的纯文本，没有锁。
> 锚点：`ingest_service.py:64-70`、`:25-40`

**K7 「`create_time` 是什么？」**
> 一次上传里 `datetime.now()` 取一次值，**同批所有 chunk 共用**，格式 `%Y-%m-%d %H:%M:%S`；它同时是 BM25 内容指纹的一个维度。
> ↳ 追问「为什么不是每片各自取时间」：同一文档的 chunk 时间应该一致，指纹里我取 `max(create_time)`，各自取值反而引入无意义抖动。
> 锚点：`legal_chunker.py:156`、`:213`、`hybrid_retriever.py:50-63`

**K8 「入库清洗掉的最典型噪声是什么？」**
> 三类：目录区（`^目\s*录$` 这类整行）、重复出现的法名行、"（2018年修正）"这类括号说明行；另外我会把**首个"第X编/第X条"之前的内容整段截掉**，因为立法说明和目录里没有条文。还有个隐蔽的：首个法条之前的编/章/节行会被吞掉不入正文，只保留"最近一次"的层级做快照。
> ↳ 追问「正文里"根据第十条规定"会不会被当成新条」：不会，条标题正则要求条号后**必须跟空白**（含全角空格），引用式写法没这个格式。
> ↳ 再追问「换行丢失、连排版条考虑了吗」：有，`INLINE_ARTICLE_BREAK_PATTERN` 用负向后视把行内连排的"第X条"强行断行再进状态机。
> 🔇 接招：法名黑名单那行写死了"中华人民共和国刑法"，换一部法要加 pattern——被问"换个领域能用吗"就如实说这里要配。
> 锚点：`legal_preprocess.py:11-15`、`:30-36`、`:50-57`、`:60-91`、`legal_chunker.py:88`

### 13.7 记忆与会话存储（7 组）

**M1 「三层压缩具体怎么算？」**
> ①分离旧摘要（多条只取最后一条做增量基线）②滑窗保留最近 3 轮 ③总轮次 ≥5 且更旧轮次非空时，把旧轮交给轻量模型增量摘要（≤1500 字）④重建为 `[SystemMessage(摘要)] + 最近轮` ⑤按 4000 token 预算从最旧轮开始删，**下限 1 轮**。
> ↳ 追问「trigger 为什么是 5」：不是常量，代码里夹紧成 `max(keep+1, configured)`，保证 trigger 一定大于窗口，否则"所有轮既保留又被摘要"逻辑自相矛盾。
> ↳ 再追问「摘要会被预算裁掉吗」：不会，裁剪只作用于最近轮次数组，摘要永远先拼回去——裁到只剩摘要就等于没对话了。
> ↳ 再再追问「为什么硬留 1 轮」：宁可超预算也不能裁空，否则最后一问完全没有上文。
> 锚点：`history_store.py:188-286`、`:212-216`、`:246-273`

**M2 「token 怎么数的？」**
> 估算 `max(1, len(content)//2) + 6`：中文 1 token ≈ 1.5–2 汉字，取 len/2 折中，`+6` 是消息结构开销的固定项。requirements 里装了 `tiktoken` 但主链路不用。
> ↳ 追问「为什么不用 tiktoken」：目标是稳定控上限、不是精确计费；而且 Qwen 的 tokenizer 不等于 cl100k，用 tiktoken 数出来反而误导。
> ↳ 再追问「`+6` 对不同角色有区别吗」：没有，所有消息一视同仁，代码里它就是个常量 `role_overhead`。
> 锚点：`history_store.py:64-82`

**M3 「摘要为什么用轻量模型？会不会越滚越大？」**
> 摘要不需要最强推理但每轮都可能触发、成本敏感，`qwen3.8-flash` 便宜、延迟低、输出更短更稳。膨胀两道闸：1500 字截断 + 增量更新 prompt 明写"不要简单重复"，并要求 6–12 条要点。
> ↳ 追问「摘要模型挂了」：`_fallback_summary` 把旧摘要 + transcript 拼接后截断，**保证压缩永不因外部依赖失败而中断对话**。
> ↳ 再追问「怎么证明不膨胀」：有一条幂等测试——同一份历史压两次，第二次体积不增长。
> 锚点：`history_store.py:94-116`、`:119-163`、`test/test_memory_compression.py`

**M4 「历史文件为什么要加锁原子写？」**
> 旧实现是"全量读 → 压缩 → 覆盖写"，同会话并发写有竞态。现在 `_atomic_write` 用稳定的 `{path}.lock` 做 `fcntl.flock(LOCK_EX)`，写临时文件 `{path}.{pid}.tmp`，`flush + fsync` 后 `os.replace` 原子替换。
> ↳ 追问「为什么锁文件不能带 pid」：给各自的临时文件加锁根本不互斥，锁必须打在**所有写者都会碰到的同一个名字**上。
> ↳ 再追问「锁文件一直残留？」：`.lock` 是常驻边车，只有 `delete_history` 清它；同时 `list_session_ids` 显式排除 `.lock/.tmp`——这里我踩过坑：锁文件名也是 `chat_` 开头，一开始会话列表会冒**幽灵会话**，是单测逼出来的回归。
> ↳ 再再追问「flock 会阻塞多久」：没设 `LOCK_NB`，是阻塞式；本地单用户竞争极短（写只是一次 JSON 覆盖）。真要防长阻塞我会加超时。
> 🔇 接招：Windows 没有 `fcntl`，导入失败时我置 `fcntl = None` 并跳过加锁——只剩"临时文件 + 原子替换"的无互斥保护；Linux/macOS 才有真锁。
> 锚点：`history_store.py:21-24`、`:27-50`、`:453-456`、`:470-480`

**M5 「会话怎么排序、标题怎么不被覆盖？」**
> 排序三元组：置顶优先、`updated_at` 倒序、id 小写。自动标题取首次提问前 28 字，`set_auto_session_title` 只在"既没有 title 又不是 manual"时写；手动改名走 `manual=True`、长度上限 80。
> 锚点：`history_store.py:398-417`、`:445-468`、`api/main.py:126-133`、`:189`、`:280`

**M6 「重新生成为什么要临时会话？」**
> 我要"用历史前缀重答某一轮"但不想改链：新建 `regen_{uuid}` 一次性会话，把目标问题**之前**的历史原样写进去（`compress=False` 避免压缩改变前缀、`touch=False` 避免污染排序时间），跑完覆盖那一条答案、`finally` 删临时会话。它也不会出现在列表里，因为 `list_session_ids` 只认 `chat_` 前缀。
> ↳ 追问「为什么 `compress=False`」：如果前缀被压缩，重答时的上下文和用户当初看到的不一样，等于换了输入。
> 锚点：`api/main.py:243-249`、`:314-316`、`history_store.py:419-433`

**M7 「历史读取有缓存吗？损坏会怎样？」**
> 没有缓存，`get_history` 每次新建对象、`messages` 每次重读盘——这是刻意的，磁盘即权威，前端也因此能在多标签页下保持一致。读取只兜 `FileNotFoundError` 与 `JSONDecodeError`（返回空列表）。
> ↳ 追问「为什么不做缓存」：会话量小，且缓存要和"写盘即压缩"的语义对齐，收益不如一致性重要。
> 🔇 接招：非 list 的 JSON、编码错误这类异常目前会外泄；写侧只有 flock 互斥，`add_messages` 的"读-改-写"整体不在锁内，同会话高并发理论上会丢更新。
> 锚点：`history_store.py:321-338`、`:302-318`

### 13.8 测试、数字与口径（6 组）

**T1 「63 个单测怎么做到不联网、不要密钥？」**
> 四类手段：假对象（假 chat model、假 MCP 执行器、`FakeChroma`）、patch 掉摘要、临时目录代替真实 `chat_history/`、以及一个真起子进程但不联网的 `echo_mcp_server.py` 验证长驻握手与逐工具 schema。分布：memory 6 / metadata 6 / batching 2 / agent 流式 4 / API 8 / 检索增强 15 / 切分与存储 9 / MCP 与 schema 13。
> ↳ 追问「哪些没测」：真实模型输出质量（要密钥和人工判断）、前端（只有 `npm run build` 的编译期校验）、`rrf_fuse` 的去重键本身。
> 锚点：`backend/test/`、第 7 节命令 1

**T2 「你给的每个数字，对照条件是什么？」**
> 全部是"同模型、同机器、同问题"：1 块/TTFT 1164ms vs 13 块/378ms（同 qwen-max）；1.9ms vs 284.8ms（echo server 各 6 次中位数，不含模型时间）；10427ms vs 808ms（qwen3.8-max 思考开关）；128→130 chunk、825→600 字、超限 0（同一部刑法重新切分）。
> ↳ 追问「所以你不能说什么」：不能说"延迟降低 3 倍"这类跨条件结论，也不能给任何质量提升百分比。
> 锚点：第 7 节 8 条复跑命令、第 11.2 表

**T3 「CI 跑什么、不跑什么？」**
> 后端 63 例 + 覆盖率产物 + 前端 `npm run build`；不跑需要密钥的 live 用例、不跑 Docker 构建、不做端到端。CI 里不需要 `DASHSCOPE_API_KEY`，因为所有用例都打桩或走临时目录。
> 锚点：`.github/workflows/ci.yml`、`backend/requirements-dev.txt`

**T4 「为什么用 Chroma 而不是 Milvus/pgvector？」**
> 本地持久化零运维，`PersistentClient` 目录能直接 bind mount 进容器；当前瓶颈在 BM25 全量常驻而不是向量层。
> ↳ 追问「换库要改多少」：`VectorStoreService` 那两个方法——检索层是注入 callable，业务不动。
> 🔇 接招：`get_all_documents` 目前访问了 Chroma 私有 `_collection`（代码里带 `# noqa: SLF001`），170 条规模没问题，万级要改成分页 `get`。被读到那一行我就直接认，并说改法。
> 锚点：`infra/vector_store.py:7-37`、`rag_service.py:49-64`

**T5 「LangChain 版本上你踩到什么？」**
> 三个：`RunnableLambda` 包 async 生成器不能同步 `.stream()`；`RunnableWithMessageHistory` 在 1.4 已标 deprecated（官方指向 LangGraph 持久化，启动会有 warning，我保留它是因为迁移等于重写记忆层）；可变对象能穿透包装器传给链内——sink 那套就靠这个，我是先写探针脚本实测确认才用的。
> 锚点：`rag_service.py:93-110`、`:112-158`

**T6 「这个项目跟教程版 RAG 的差别在哪？」**（收尾必用，讲差异化）
> 三点：① 分块按法律文本结构做，11 个层级元数据，条号可核对；② 邻条扩展和引用溯源都**建立在这套元数据上**，通用 RAG 抄不走；③ 我认这个领域的特有难点——条文时效性：已废止条文要打失效标记并在检索时过滤，这是我列在计划里的数据面第一件事。
> 锚点：`legal_chunker.py:212-222`、`neighbor_expansion.py`、`citations.py`

### 13.9 被问到「你为什么不……」的通用三段答式

1. **承认约束**："我这是单机 4090、单用户、170 条向量的规模。"
2. **给出取舍**："所以我把成本花在 X 上，而不是 Y——Y 的收益要到某个规模才出现。"
3. **留出路**："真要上，改动点在 `文件:行号`，接口已经隔离好了。"

被追问"你这算生产级吗"，一句收口：**"这是能自证的原型，不是生产系统——用户体系、跨进程限流、质量基线我列在下一步计划里。"**（说"我知道边界在哪"比说"我做到了"更抗追问。）

</details>
