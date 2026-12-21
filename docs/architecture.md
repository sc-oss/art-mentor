# art-mentor 架构说明

> 面向要改代码的人。回答三个问题：**一次请求怎么流动**、**每个文件负责什么**、**改动会牵动哪里**。
> 学习顺序与改造路线见 [learning-roadmap.md](learning-roadmap.md)。

---

## 1. 分层与依赖方向

```
front/  (Vue3 + TS)
   │  SSE over HTTP
   ▼
app/backend/   ← HTTP 边界：路由、Pydantic 模型、SSE 桥接、取消
   │  只依赖 app.agent 的公开 API（AgentRuntime）
   ▼
app/agent/     ← 领域逻辑：LangGraph 编排、提示词、检索、记忆、模型
   │
   ▼
外部依赖：DashScope(模型/向量化) · 博查(联网) · Milvus/Postgres/Redis(可选)
```

**依赖是单向的**：`backend` 可以 import `agent`，`agent` 绝不 import `backend`。
所以你可以把 `app/agent` 整个抽出来当 SDK 用（`scripts/smoke_agent.py` 就是这么用的，
它完全不经过 HTTP）。

---

## 2. 一次请求的完整时序

```
① 前端 Composer.vue 回车
      ↓ client.ts: fetch('/api/v1/chat/stream') + getReader() + 按 \n\n 切分
② chat_router.stream()
      ↓ 校验 ChatRequest；返回 StreamingResponse(media_type="text/event-stream")
      ↓ 响应头带 X-Accel-Buffering: no（防止反向代理缓冲）
③ ChatService.stream_events()
      ├─ 立刻 yield {"type":"status"}
      ├─ 起后台线程：threading.Thread(target=worker)
      ├─ 线程内同步跑 runtime.stream(...)
      └─ 节点里 emit() → run_coroutine_threadsafe → asyncio.Queue → async for 取出 → yield
④ AgentRuntime.stream()
      ├─ prepare：合并配置(user_id/thread_id/max_iterations) + 取记忆上下文
      ├─ create_initial_state(...)  ← 组装 VolunteerState
      └─ graph.stream(state, config, stream_mode="updates")
⑤ LangGraph 调度（关键：superstep 语义）
      superstep 1: intent（clarify/chitchat 直接到各自节点并 END；其余进入志愿主链路）
      superstep 2: profile
      superstep 3: plan
      superstep 4: web_search ∥ local_rag     ← 同一 superstep，真正的并行
      superstep 5: fuse                        ← 两条入边都满足才执行，故只执行一次
      superstep 6: recommend（仅 response_mode=recommend）或直接 finalize（consult/followup）
      superstep 7: finalize（或 recommend 后 reflect，回到 superstep 4 补搜，iteration+1；仅 ENABLE_REFLECT=true 时可能）
⑥ 每个节点 emit phase/timing 事件（timing 含 elapsed_ms）→ SSE 下发
⑦ finalize 流式 emit answer_delta → 线程结束 → emit {"type":"final"} → emit {"type":"done"} → 主协程 break
⑧ finally: stop_event.set()（即使客户端已断开，也让线程尽快收尾）
```

### 事件类型与产生者

| 事件 | 产生位置 | 前端消费 |
| --- | --- | --- |
| `status` | ChatService（立即发） | 显示"已接收" |
| `route` | `nodes.intent` | 显示走了志愿链路还是闲聊 |
| `phase` | 所有节点的 `_phase()` | `PhaseTimeline` 步骤条 |
| `profile` | `nodes.profile` | 左栏画像 + 追问 |
| `sources` | `nodes.web_search` / `local_rag` | `SourceList` |
| `recommendation` | `nodes.recommend` | `RecommendationPanel`（冲稳保） |
| `final` | ChatService（线程结束时） | 正文气泡 + 推荐面板 |
| `error` | 任意异常 | 错误提示（**HTTP 仍是 200**） |
| `done` | ChatService | 收尾、复位 loading |

> `done` 是**客户端可见**的结束哨兵。曾经的 bug：服务端把它当内部信号直接 break，
> 前端永远等不到收尾 —— 现在先 `yield` 再 break。

---

## 3. 十一个节点各自干什么

| 节点 | 输入 | 做什么 | 写 state | 降级策略 |
| --- | --- | --- | --- | --- |
| `intent` | query + 上下文 | 规则 + LLM 分类，产出 `response_mode`（recommend/consult/followup/clarify/chitchat）与 `route` | `response_mode` `route` `intent_category` `intent_reason` | 正则规则层；LLM 不可用/低置信度落到 clarify |
| `clarify` | query | 信息不足时追问（按分数推荐 / 先讲政策等），不检索、不推荐 | `answer` `follow_up_questions` | 固定追问话术 |
| `chitchat` | query | 共情闲聊，不追问分数、不主动推荐 | `answer` | 固定兜底话术（鲸导师） |
| `profile` | query+记忆 | 抽取/合并考生画像，补综合分估算；补全统考位次（官方）与综合分位次（模拟） | `profile` `profile_missing` `follow_up_questions` | 保留已有画像，missing 用固定字段表 |
| `plan` | profile | 生成 web/local 两路检索词 | `plan` `search_plan` | `default_search_plan()` 规则生成 |
| `web_search` | search_plan | 博查检索（默认限定 2026 日期范围）→ 结构化证据（可信度分级） | `web_evidence` `retrieval_stats` `web_search_trace` | 空结果继续跑 |
| `local_rag` | search_plan | 本地知识库检索 → 结构化证据 | `local_evidence` `retrieval_stats` `local_rag_trace` | 向量不可用退关键词检索 |
| `fuse` | 两路证据 | 去重、按可靠性/相关度排序、规则审计、建 source_index（确定性，不调 LLM） | `evidence_pool` `source_index` `audit_flags` `gaps` | 无证据时返回固定缺口提示 |
| `recommend` | 画像（+证据） | 仅 `response_mode=recommend` 时执行：产出冲/稳/保三档结构化建议；意图专业优先/过滤、证据校验（每档至少 3 条）；结构化成功时直接返回，否则回落到模型；头部有非推荐模式的防御性跳过 | `recommendations` `recommendation_summary` `recommendation_source` `eligibility` `needs_more` | 无证据→给"需补充信息"文案 |
| `reflect` | gaps | 针对缺口生成补充检索计划（默认关闭，`ENABLE_REFLECT=true` 才启用） | `supplementary_queries` `iteration+1` | 用规则计划补位 |
| `finalize` | 画像 + 推荐/证据 | 流式生成答复：推荐模式用 `FINALIZE_SYSTEM`（成绩分析 + 志愿建议）；咨询模式用 `FINALIZE_CONSULT_SYSTEM`（直接答政策/折算，不出现冲稳保和院校列表） | `answer` | 流式失败→一次性重试→`_compose_answer`；咨询模式兜底 `_compose_consult_answer` |

**最终答复口径**（2026-12 调整）：回答只保留「成绩分析」（综合分/折算口径、文化/统考、资格线）与
「志愿建议」概览（冲/稳/保数量与参考投档线区间），**不包含本地知识库内容，不带 `[WEB]/[LOC]` 引用，
不生成「参考资料」，也不展示「链路 / 命中数」**；详细院校在下方「志愿建议 · 共 N 条」的冲/稳/保三档中展示。
`source_index` 与 `sources` 仍保留在后端状态/接口中，便于调试，但前端消息气泡不再展示。
**答复模式路由（2026-12 调整，P1）**：`intent` 产出 `response_mode`（recommend / consult / followup / clarify / chitchat），不再使用 `need_recommend` 布尔值。分三层：
1. 规则层（P0）：否定推荐 / 只问规则 > 转折后的明确推荐 > 上一轮卡片上下文继承（重排→recommend，指代→followup）> 推荐词 > 咨询词 > 意图分类；规则无法确定时返回 clarify（confidence=0）。
2. LLM 分类层：规则低置信度时调用 `qwen-flash`（`ROUTE_SYSTEM`），输出 `response_mode` / `confidence` / `explicit_recommend` / `knowledge_question` / `negates_recommend` / `references_previous`。`confidence < 0.8`、非法值或无卡片的 followup 一律降级为 `clarify`。
3. 澄清层：`clarify` 节点不检索、不推荐，只问“按分数推荐 / 先讲政策”，并给出两个可点击选项。
上下文继承：`runtime._prepare` 读取上一轮助手消息附件中的 `response_mode` 与 `recommendations`，写入 `previous_response_mode` / `previous_has_recommendations` / `previous_recommendations`；followup 使用 `FINALIZE_FOLLOWUP_SYSTEM` 基于上一轮卡片回答（如“这些院校学费多少”），不重新出卡片；要求“重排/再推荐/换一版”则走 recommend。
双保险：`fuse` 后仅 `response_mode=recommend` 才进入 `recommend`；`recommend` 节点入口再校验一次（非推荐模式直接跳过）；`finalize` 对非推荐模式强制清空 `recommendations` 后才返回。
结果：consult/followup 的 `final` 事件推荐为空，前端隐藏卡片；咨询模式仍使用 `FINALIZE_CONSULT_SYSTEM` 与已核实的折算口径（如湖南美术与设计类：文化×30% + 专业×70%）。

**P2：日常聊天平衡与路由评测**：`chitchat` 正式纳入路由候选——规则层识别情绪/日常线索（好难、压力、焦虑、迷茫等），LLM 分类器也可输出 `chitchat`；命中后不进入画像/检索/推荐，直接走 `CHITCHAT_SYSTEM`（提示词要求先共情，不追问分数、不主动推荐）。只有存在明确办事诉求但信息不足时才落到 `clarify`。每次 intent 写结构化日志 `router_decision {...}`（含 mode/source/confidence/signals/category/query_hash），并追加一行到 `logs/router_decisions.jsonl`；可用 [scripts/aggregate_router_logs.py](../scripts/aggregate_router_logs.py) 聚合观察模式分布、来源、低置信度占比与 chitchat/recommend/consult 平衡（也兼容 `.tmp/backend.log` 文本日志，含被控制台折行的 JSON）。规则回归集扩展到 `scripts/router_cases.json` 的 77 条，[scripts/eval_router.py](../scripts/eval_router.py) 输出 `77/77` 与模式分布。按需求不加用户反馈按钮。
`finalize` 会把「SQL 结构化推荐」与「RAG+Web 整合后的证据池」一起交给模型生成答复；即便两路检索都没有证据，仍基于 SQL 与画像作答；证据只用于修正事实与风险判断，不产生引用标记。

**稳健性 / 可观测（2026-12 调整）**：应用启动时在后台线程预热 Agent 运行时（`ensure_ready` + embedding 探测），不阻塞启动，同时消除首个请求的初始化等待；补搜默认关闭（`ENABLE_REFLECT=false`）。每个图节点执行完成后通过 SSE 发出 `{"type":"timing","node":...,"elapsed_ms":...}`，并写结构化日志 `node_timing {...}`（含 `thread_id`、`iteration`；失败含 `error`；节点 ≥5s / 请求 ≥15s 标 `slow=true`）；请求结束另有 `node=total` 的端到端耗时。`finalize` 改为流式：逐段 SSE 发出 `{"type":"answer_delta","delta":"..."}`，结束时 `final` 事件仍带完整答案（前端收到 delta 后实时渲染，收到 final 后以完整答案覆盖）。
历史会话中的旧版长回答在展示时会由 `front/src/utils/legacy.ts` 自动清理：去掉「参考资料」、「下一步要补充的信息」、审计提示与「暂不推荐」等旧段落，推荐卡片仍保留。
助手消息的推荐卡片通过 `message_artifacts` 表（按回答内容哈希关联）持久化，`runtime.history()` 回放时挂回 `recommendations` 字段，刷新页面仍能显示冲/稳/保卡片。
`splitDisclaimer()` 会把回答末尾的「数据与合规提示」拆出，渲染在推荐卡片最下方；推荐面板按档分行（冲 → 稳 → 保），每档内卡片横向铺开并自动换行（桌面约 5 张/行，窄屏自动减列）。
回答最下方再追加「扩展提问」建议（由最后一条带推荐卡片的回答生成，历史会话同样显示，点击填入输入框）。

**位次与意向专业（2026-12 调整）**：`score_rank` 表保存湖南 2026 美术与设计类位次；官方统考一分段来自湖南省教育考试院，综合分一分段未公布，当前为模拟分布（内部 `is_simulated=1`，后续真实数据补齐后替换）。回答与卡片不展示「模拟/官方」来源标注，只呈现位次数字。`_structured_recommend()` 优先按意向专业匹配专业组名称/科类，并在卡片上展示意向专业；由于投档线库只有专业组级别、没有组内专业名单，无法保证某专业组一定开设该意向专业。证据池中的停招/冲突信息会移除或标注卡片，但每档至少保留 3 条。联网检索默认限定 2026 年（`WEB_SEARCH_YEAR`），重排保持关闭。

**速度优化（2026-12 调整）**：`intent` 高置信时直接用规则结果、`profile` 核心字段齐全且输入无分数/位次冲突时跳过抽取、`plan` 用 `default_search_plan()` 规则生成；未命中规则的辅助任务走 `fast_model`（默认 `qwen-flash`，本机 `qwen-turbo` 未开通）；web/local 单通道内多检索词并发执行（`search_max_workers`，默认 3）；检索结果进程内缓存（`search_cache_ttl`，默认 1800s，知识库增删后自动清空）。

**轻量鉴权（2026-12 调整）**：用户端按设备区分——浏览器首次请求用 `X-Device-Id` 绑定签名 HttpOnly Cookie `art_mentor_device`，后续以 Cookie 为准（避免所有设备共用 `u1`）；管理端通过 `/api/v1/admin/login` 账号密码登录，`/api/v1/knowledge/*` 全部要求管理员会话；账号密码与 `AUTH_SECRET` 从 `.env` 读取。这是 MVP 级方案（设备可被清除/伪造、未接入正式账号体系），生产环境应替换为宿主统一登录。

---

## 4. 文件职责速查

### 后端 · HTTP 层
| 文件 | 职责 |
| --- | --- |
| [main.py](../main.py) | 启动入口，读 `.env` 的 HOST/PORT，调 uvicorn |
| [app_main.py](../app/app_main.py) | `create_app()`：CORS、lifespan（关闭 checkpointer）、挂 5 个路由 |
| [config/settings.py](../app/backend/config/settings.py) | Web 层设置（pydantic-settings），**只管服务，不管 Agent 参数** |
| [router/health_router.py](../app/backend/router/health_router.py) | `/health`（轻）、`/health/deep`（真探测依赖） |
| [router/chat_router.py](../app/backend/router/chat_router.py) | 对话主接口：SSE 流式、一次性、历史、重置、画像 |
| [router/knowledge_router.py](../app/backend/router/knowledge_router.py) | 知识库：状态、检索、灌库 |
| [router/meta_router.py](../app/backend/router/meta_router.py) | 下拉选项 + 起手问题；画像的等价入口 |
| [schemas/chat.py](../app/backend/schemas/chat.py) | 所有请求/响应模型（**改字段必改这里**） |
| [service/chat_service.py](../app/backend/service/chat_service.py) | HTTP↔图 的桥：单例、线程+队列、取消、事件白名单 |

### Agent 层
| 文件 | 职责 |
| --- | --- |
| [config.py](../app/agent/config.py) | `AppConfig`（frozen dataclass）与加载顺序：**env > config.json > 默认** |
| [state.py](../app/agent/state.py) | `VolunteerState` 定义、`create_initial_state`、reducer |
| [prompts.py](../app/agent/prompts.py) | 9 个 system prompt，首行 `【任务:xxx】` 标签 |
| [llm.py](../app/agent/llm.py) | 模型工厂（tongyi/openai/mock）、`invoke_text`、JSON 兜底、离线 Mock；辅助任务按 `fast_model` 选小模型 |
| [nodes.py](../app/agent/nodes.py) | 11 个节点实现 + 规则意图/画像/检索计划 + JSON 解析 + 并行检索 |
| [graph.py](../app/agent/graph.py) | 节点注册、条件边、并行扇出/汇聚、编译 |
| [runtime.py](../app/agent/runtime.py) | 运行时装配：记忆/rag/checkpointer/图，对外提供 stream/run/history |
| [tools.py](../app/agent/tools.py) | 博查搜索、知识库检索（带进程内缓存）、综合分折算、检索计划兜底 |
| [query_cache.py](../app/agent/query_cache.py) | 线程安全 TTL 查询缓存（web/local 检索结果复用） |
| [checkpointer.py](../app/agent/checkpointer.py) | postgres → redis → memory 降级；连接生命周期 |

### RAG（LlamaIndex 检索引擎）
| 文件 | 职责 |
| --- | --- |
| [rag/core.py](../app/agent/rag/core.py) | `RAGSystem`：LlamaIndex 混合检索（向量+BM25 RRF）、灌库、统计；可选 Qdrant / 本地 SQLite 向量库；元数据过滤/年份隔离 |
| [rag/llama_components.py](../app/agent/rag/llama_components.py) | LlamaIndex 组件：`PlatformEmbedding`（BaseEmbedding 适配）、`BM25Index/BM25Retriever`、`VectorRetriever`、`QdrantVectorRetriever`、`HybridRetriever`（加权 RRF） |
| [rag/embeddings.py](../app/agent/rag/embeddings.py) | Embedding 主备链：主 bge-m3（本地 Ollama）→ 备 DashScope v3（1024）→ 关键词兜底；超时/维度校验/内网代理绕过 |
| [rag/local_store.py](../app/agent/rag/local_store.py) | SQLite + NumPy 本地向量库：文本（含无向量兜底）+ 向量持久化 |
| [rag/ingest.py](../app/agent/rag/ingest.py) | 灌库 CLI：`--path/--rebuild/--stats/--search` |

> 向量库切换：`RAG_BACKEND=qdrant` + `QDRANT_URL`（可选 `QDRANT_API_KEY`），collection 复用 `RAG_COLLECTION`；
> 启动时探测，不可达自动降级为本地 SQLite。文本/BM25 始终存本地 SQLite，Qdrant 只承担向量检索。

### 管理端知识库（上传 / 任务 / 文档）
| 接口 | 说明 |
| --- | --- |
| `POST /api/v1/knowledge/upload` | multipart：单文件 + 必填元数据（title/source_type/year/province/art_category/batch/doc_type）；返回 202 + `job_id` |
| `GET /api/v1/knowledge/jobs`、`GET /api/v1/knowledge/jobs/{id}` | 任务进度（queued / running / done / failed） |
| `GET /api/v1/knowledge/documents` | 文档列表（按 doc_id 聚合分块数 / 向量化数 / 元数据） |
| `DELETE /api/v1/knowledge/documents/{doc_id}` | 删除本地 chunks + Qdrant points + `data/uploads` 下对应文件 |

- 每次上传生成**新的 doc_id**（同名文件不覆盖，永远新建版本）。
- 归一化 md：`data/uploads/corpus/<doc_id>.md`（带 front-matter）；原文件：`data/uploads/raw/<doc_id>.<ext>`。
- 文件类型 `.md / .markdown / .txt`（UTF-8，≤ 5MB）；元数据全部必填。
- 灌库由后台**单线程队列**串行执行（避免并发 embedding 压垮 bge-m3），任务状态存内存，重启清空。
- 服务实现：[knowledge_service.py](../app/backend/service/knowledge_service.py)；路由：[knowledge_router.py](../app/backend/router/knowledge_router.py)。

### Memory
| 文件 | 职责 |
| --- | --- |
| [memory/manager.py](../app/agent/memory/manager.py) | `MemoryManager` 门面（上层只认它） |
| [memory/base.py](../app/agent/memory/base.py) | `MemoryType` / `MemoryEntry` / `BaseMemory` 抽象 |
| [memory/sqlite_store.py](../app/agent/memory/sqlite_store.py) | 本地兜底存储（short_term_messages / short_term_summaries / memory_entries / user_profiles / message_artifacts） |
| [memory/backends.py](../app/agent/memory/backends.py) | Redis 短期 / Postgres 长期（连不上就降级） |

### 数据与脚本
| 文件 | 职责 |
| --- | --- |
| [scripts/seed_rank_data.py](../scripts/seed_rank_data.py) | 灌入湖南 2026 美术与设计类位次数据（官方统考一分段 + 模拟综合分分段） |
| [data/hunan_2026_art_tongkao_rank.json](../data/hunan_2026_art_tongkao_rank.json) | 官方统考一分段快照（湖南省教育考试院） |

### 前端
| 文件 | 职责 |
| --- | --- |
| [front/src/types.ts](../front/src/types.ts) | **后端契约的 TS 镜像**，含 SSE 事件联合类型、知识库任务/文档类型 |
| [front/src/api/client.ts](../front/src/api/client.ts) | 接口客户端（对话 + 知识库上传/任务/文档）；`streamChat` 手工 SSE 解析 |
| [front/src/router/index.ts](../front/src/router/index.ts) | 路由分层：`/` 用户端对话、`/admin/knowledge` 管理端知识库 |
| [front/src/App.vue](../front/src/App.vue) | RouterView 壳（页面切换） |
| [front/src/views/ChatView.vue](../front/src/views/ChatView.vue) | 用户端对话：聊天优先的双端布局（桌面侧栏 / 移动端抽屉），空会话欢迎 + 示例问题 |
| [front/src/views/KnowledgeView.vue](../front/src/views/KnowledgeView.vue) | 管理端：上传表单、任务轮询、文档列表/删除、检索测试 |
| [components/PhaseTimeline.vue](../front/src/components/PhaseTimeline.vue) | 8 节点进度条 |
| [components/RecommendationPanel.vue](../front/src/components/RecommendationPanel.vue) | 冲/稳/保卡片 |
| [components/SourceList.vue](../front/src/components/SourceList.vue) | 来源列表 + 引用高亮（当前不在消息气泡中展示，保留组件备用） |
| [components/ChatSidebar.vue](../front/src/components/ChatSidebar.vue) | 侧栏：新对话 + 当前会话；**左下角考生画像入口 + 画像编辑弹窗**（移动端抽屉） |
| [components/Composer.vue](../front/src/components/Composer.vue) | 聊天输入框：自动增高、圆形发送 / 停止按钮 |
| [components/ExtensionQuestions.vue](../front/src/components/ExtensionQuestions.vue) | 回答最下方的「扩展提问」建议（基于推荐卡片生成，点击填入输入框） |
| [utils/markdown.ts](../front/src/utils/markdown.ts) | 轻量 Markdown→HTML（转义防 XSS） |
| [utils/legacy.ts](../front/src/utils/legacy.ts) | 旧版长回答展示层清理（去审计/参考资料/下一步/暂不推荐旧段落，保留推荐卡片） |

---

## 5. 配置体系（两套，别搞混）

| 层 | 加载器 | 覆盖顺序 | 管什么 |
| --- | --- | --- | --- |
| Web 层 | `AppSettings`（pydantic-settings） | 真实环境变量 > `.env` > 默认 | HOST/PORT/CORS/日志 |
| Agent 层 | `AppConfig.from_file()` | 环境变量 > `config.json` > 默认 | 模型、检索、记忆、存储、RAG |

Agent 层的 `config.py` **在模块导入时就 load_dotenv**，所以 CLI、脚本、服务读的是同一份配置
（早期版本忘了这一步，导致命令行灌库读不到 Key）。

请求级覆盖走 `config.with_overrides(user_id=..., thread_id=..., max_iterations=...)`，
**不会**污染全局配置（frozen dataclass + `dataclasses.replace`）。

---

## 6. 降级矩阵（为什么没装 Milvus 也能跑）

| 能力 | 首选 | 降级 | 触发条件 |
| --- | --- | --- | --- |
| 会话状态 | Postgres checkpointer | Redis → 内存 | 地址为空或 TCP 不通 |
| 短期记忆 | Redis list+TTL | SQLite | 同上 |
| 长期记忆 | Postgres | SQLite | 同上 |
| 语义记忆 | Milvus | 本地 SQLite 语义检索 | `ENABLE_MILVUS=false` 或 host 为空/不可达 |
| RAG 向量库 | Qdrant（`RAG_BACKEND=qdrant`） | 本地 SQLite+NumPy | 未配置 / 启动时连接失败 |
| 本地知识库检索 | LlamaIndex 全局混合（向量 + BM25，RRF） | 纯 BM25 关键词 | embedding 不可用 / 维度不一致（自动，5 分钟探测缓存） |
| 向量化 | 主 bge-m3（本地 Ollama） | 备 DashScope v3（1024）→ 关键词检索 | 主服务超时/不可达 → 备用；主备均失败或维度不一致 → 关键词 |
| 联网搜索 | 博查 | 空结果 + 审计提示 | 无 Key / 额度用尽 / 网络失败 |
| 模型 | ChatTongyi | Mock（离线样例） | `LLM_PROVIDER=mock`；真实调用失败时节点走规则兜底 |
| 最终答复 | 模型生成 | `_compose_answer()` 确定性拼接 | 模型调用失败 |

**设计意图**：任何单点故障都不该让整条链路 500。你可以在 `/health/deep` 里看到**实际生效**的后端。

---

## 7. 已知约束

1. **单进程单例**：`ChatService` 是 `lru_cache(maxsize=1)` 的进程级单例；图与会话状态共享。
   多 worker 部署需要重新设计（会话亲和或外部 checkpointer + 无状态 worker）。
2. **checkpointer=memory 时重启丢 LangGraph 状态**：对话历史仍在 SQLite（`data/art_mentor.db`），
   多轮上下文靠短期记忆注入，不依赖图的持久状态。
3. **节点级流式**：无 token 级打字机效果（见 roadmap 第 5 节第 2 条）。
4. **无鉴权**：接口没有身份校验，`user_id` 由客户端自报。
5. **本地向量库上限**：数千到数万条分块（本项目 81 篇 / 约 176 块），再大需要接入外部向量库（Milvus / Qdrant）。
