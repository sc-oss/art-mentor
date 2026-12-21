# art-mentor · 艺术生志愿填报 Agent 系统

用 **LangGraph** 编排的志愿填报顾问：先识别意图与答复模式（`recommend` / `consult` / `followup` / `clarify` / `chitchat`），
只有推荐模式才结合 **联网搜索 + 本地 RAG 知识库** 产出 **冲 / 稳 / 保** 三档卡片；政策与折算走咨询，基于上一轮卡片追问不重复出卡片，
信息不足先追问，情绪/日常对话走共情闲聊。

- 后端：Python 3.10+（Docker 镜像使用 3.12）+ FastAPI + LangGraph 1.x + LangChain 1.x
- 前端：Vite + Vue 3 + TypeScript（SSE 流式对话）
- 模型：阿里云百炼 / DashScope（qwen-plus，可切换 OpenAI 兼容服务或离线 Mock）
- 检索：博查 Bocha 联网搜索 + 本地知识库（默认本地向量库，可选 Qdrant；记忆语义检索可选 Milvus）
- 工程设计：分层架构、可插拔存储后端、离线可测试的确定性链路

---

## 1. 功能特性

| 能力 | 说明 |
| --- | --- |
| 意图分流 | 关键词规则 + `qwen-flash` 分类器 + 上下文继承，输出 `response_mode`：`recommend` / `consult` / `followup` / `clarify` / `chitchat`；不再使用 `need_recommend` |
| 考生画像 | 从对话与历史记忆中抽取省份、科类、文化分、统考分/位次、意向专业与城市、优先策略，并落库长期记忆 |
| 检索规划 | 由规则生成 web / local 两路检索词（每路最多 3 条、总计最多 5 条），不调用 LLM |
| 并行检索 | `plan` 同时扇出到 `web_search` 与 `local_rag`（同一 superstep），在 `fuse` 汇聚 |
| 证据融合 | 去重、交叉验证、来源可靠性分级、冲突与时效审计，建立内部可追溯的引用 ID（`WEB1_1-2`、`LOC1_1-1`） |
| 志愿推荐 | 位次法为主、线差法为辅，输出结构化冲稳保三档（院校 + 专业 + 参考分/位次 + 概率区间 + 理由 + 风险）；仅 `response_mode=recommend` 出卡片 |
| 引用编号隔离 | `WEB/LOC` 编号只用于内部推理，不放入最终回答 prompt；最终答复、闲聊和历史消息展示层统一清理编号 |
| 澄清与闲聊 | `clarify` 只追问不检索；`chitchat` 先共情、不追问分数、不主动推荐，两条路径均不生成卡片 |
| 补搜循环 | `ENABLE_REFLECT=true`、证据不足且未达迭代上限时走 `reflect` 补搜一轮，`iteration` 收敛（默认关闭） |
| 记忆 | 短期记忆（Redis / SQLite）+ 长期记忆（Postgres / SQLite）+ 考生画像，跨会话注入提示词 |
| 流式 | SSE 逐事件推送 status / route / phase / profile / sources / recommendation / answer_delta / timing / final / done |
| 取消 | 客户端断开时通过 `stop_event` 协作式取消，不再空跑完整链路 |
| 降级 | 任一外部依赖（Milvus / Postgres / Redis / 向量化 / 搜索）不可用时自动降级，链路不中断 |

---

## 2. 系统架构

### 2.1 LangGraph 流程

```text
START
  │
intent
  ├─ response_mode=clarify ──────────────> clarify ───────────────────> END
  ├─ response_mode=chitchat / 不相关 ────> chitchat ──────────────────> END
  └─ 志愿主链路（recommend / consult / followup）
        │
        ▼
      profile ──> plan ─┬─> web_search（博查联网检索）─┐
                        └─> local_rag（本地知识库检索）─┴─> fuse
                                                              │
                          ┌───────────────────────────────────┴───────────────────────────┐
                          │ response_mode=recommend                                   │ consult / followup
                          ▼                                                           ▼
                      recommend ──┬─> finalize ──> END                              finalize ──> END
                                  │
                                  └─ 仍有缺口且未达上限（ENABLE_REFLECT=true）
                                          │
                                          ▼
                                      reflect ──> web_search / local_rag（补搜一轮，iteration+1）
```

- 共 11 个节点：`intent`、`clarify`、`chitchat`、`profile`、`plan`、`web_search`、`local_rag`、`fuse`、`recommend`、`reflect`、`finalize`。
- 意图分流：`intent` 先走规则层，低置信度再用 `qwen-flash`（`ROUTE_SYSTEM`）分类，并结合上一轮 `response_mode` / 推荐卡片做上下文继承；`clarify` 直接追问、`chitchat` 走共情闲聊，两者不进入画像/检索/推荐。
- 并行扇出：`plan → web_search` 与 `plan → local_rag` 在同一 superstep 执行，`fuse` 每轮只触发一次（自检脚本会校验该不变量）。
- 作答模式：`fuse` 后仅 `response_mode=recommend` 进入 `recommend` 生成冲稳保卡片；`consult`（政策/折算/院校条件）与 `followup`（基于上一轮卡片追问）直接进 `finalize`，不生成新卡片。
- 循环收敛：仅当 `ENABLE_REFLECT=true`（默认关闭）且 `needs_more && iteration < max_iterations` 时走 `reflect` 补搜，并把 `iteration + 1`。
- 状态：`VolunteerState`（TypedDict），`messages` 使用 `add_messages` reducer；并行节点共写的 `retrieval_stats`、`phase` 也带 reducer，避免 LangGraph 并发写冲突。

### 2.2 目录结构

```
art-mentor/
├─ main.py                     启动入口（uvicorn）
├─ config.json                 非敏感配置（与 .env 互补，环境变量优先）
├─ .env / .env.example         密钥与开关
├─ requirements.txt            依赖清单
├─ Dockerfile                  多阶段构建：前端 + 后端（内含 Nginx web 目标）
├─ docker-compose.yml          一键部署：app + web（Nginx）
├─ docker-compose.infra.yml    可选外部服务：Milvus + Postgres + Redis + MinIO + etcd
├─ docker/                     容器 entrypoint 与 Nginx 配置
├─ app/
│  ├─ app_main.py              FastAPI 装配（CORS / lifespan / 路由注册）
│  ├─ backend/
│  │  ├─ config/settings.py    Web 层设置（pydantic-settings）
│  │  ├─ router/               health / admin / chat / knowledge / meta / profile
│  │  ├─ schemas/              Pydantic 请求响应模型
│  │  └─ service/chat_service.py  HTTP ↔ LangGraph 桥（SSE、取消、单例）
│  └─ agent/
│     ├─ config.py             AppConfig（env > config.json > 默认）
│     ├─ state.py              VolunteerState 与初始状态
│     ├─ prompts.py            各节点提示词（含【任务:xxx】标签）
│     ├─ llm.py                模型工厂（tongyi / openai / mock）
│     ├─ nodes.py              11 个节点 + 规则兜底 + 引用编号隔离
│     ├─ graph.py              StateGraph 编排与条件路由
│     ├─ runtime.py            运行时装配（记忆/RAG/checkpointer/图）
│     ├─ tools.py              博查搜索、知识库检索、综合分折算、检索计划兜底
│     ├─ checkpointer.py       postgres → redis → memory 降级
│     ├─ memory/               记忆子系统（短期/长期/画像）
│     └─ rag/                  知识库（embeddings / local_store / core / ingest）
├─ data/corpus/                10 份种子语料（政策、折算、梯度、院校专业、流程、风险）
├─ data/hunan_2026_art_tongkao_rank.json  湖南 2026 美术统考官方位次快照
├─ docs/                       架构/部署文档 + 湖南投档线 xlsx 原始表
├─ front/                      Vite + Vue3 前端
└─ scripts/                    数据构建、RAG 灌库、路由评测与自检
   ├─ build_hunan_scores.py    湖南投档线 xlsx → SQLite
   ├─ build_hunan_control_lines.py / seed_rank_data.py / gen_hunan_corpus.py / gen_hunan_control_corpus.py
   ├─ check_services.py        外部依赖连通性自检
   ├─ smoke_agent.py           Agent 链路端到端自检（可离线）
   └─ smoke_api.py             HTTP 接口端到端自检
```

---

## 3. 快速开始

### 3.1 安装依赖

```powershell
cd D:\projects\AI\art-mentor
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> 本机备注：Anaconda 的 `ensurepip` 在本机环境下会失败（安全软件拦截临时目录操作），
> 可行做法是 `python -m venv --without-pip .venv`，再用基础解释器安装到该虚拟环境：
> `python -m pip --python .venv\Scripts\python.exe install -r requirements.txt`。

### 3.2 配置

复制 `.env.example` 为 `.env`，本地开发至少填写：

```ini
DASHSCOPE_API_KEY=sk-****                      # 百炼 API Key（模型 + 向量化）
BOCHA_API_KEY=sk-****                          # 博查联网搜索 Key
ADMIN_USERNAME=admin
ADMIN_PASSWORD=<强密码>                        # 为空时管理端登录禁用
AUTH_SECRET=<随机长字符串>                      # 留空会自动生成到 data/.auth_secret
```

其余项（模型名、检索条数、迭代上限、分块大小等）都有合理默认值，详见 `.env.example`；如使用私有 embedding 服务可设置 `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY`。管理端地址：`http://127.0.0.1:5173/admin/knowledge`（用户端右上角入口已移除，直接访问该路径）。

### 3.3 构建数据与灌入本地知识库

新 clone 的仓库不包含 `data/hunan_scores.sqlite`、`data/corpus_hunan/` 与 `data/rag_local/`（均被 `.gitignore` 忽略），本地开发需先生成一次；Docker 部署会在镜像构建/首次启动时自动完成这些步骤。

```powershell
# 1) 用仓库里的 docs/*.xlsx 与官方位次 JSON 构建结构化数据
.venv\Scripts\python.exe scripts\build_hunan_scores.py
.venv\Scripts\python.exe scripts\build_hunan_control_lines.py
.venv\Scripts\python.exe scripts\seed_rank_data.py
.venv\Scripts\python.exe scripts\gen_hunan_corpus.py
.venv\Scripts\python.exe scripts\gen_hunan_control_corpus.py

# 2) 灌入种子语料 + 生成的湖南摘要语料
.venv\Scripts\python.exe -m app.agent.rag.ingest --path data/corpus --path data/corpus_hunan --rebuild
.venv\Scripts\python.exe -m app.agent.rag.ingest --stats
.venv\Scripts\python.exe -m app.agent.rag.ingest --search "综合分折算"
```

> `hunan_scores.sqlite` 包含 2024–2026 投档线、控制线与位次；其中综合分位次为模拟分布（`is_simulated=1`），仅作参考。

### 3.4 启动后端

```powershell
.venv\Scripts\python.exe main.py                 # http://127.0.0.1:8080
.venv\Scripts\python.exe main.py --port 9000 --reload
```

> 端口说明：本机 **8000 已被其他进程占用**（绑定报 `WinError 10013`），因此默认使用 **8080**。
> 如需更换，请同时修改 `.env` 的 `PORT` 与 `front/vite.config.ts` 里的代理地址。

接口文档：<http://127.0.0.1:8080/docs>

### 3.5 启动前端

```powershell
cd front
npm install
npm run dev            # http://127.0.0.1:5173（已配置 /api 与 /health 代理到 8080）
npm run build          # 生产构建
```

### 3.6 生产部署（Docker Compose 一键部署）

服务器安装 Docker（含 Compose v2）后，只需要配置 `.env` 并启动：

```bash
git clone https://github.com/sc-oss/art-mentor.git
cd art-mentor
cp .env.example .env   # 填 DASHSCOPE_API_KEY / BOCHA_API_KEY / ADMIN_PASSWORD / AUTH_SECRET
docker compose up -d --build
```

首次构建会自动生成湖南 SQLite / 控制线 / 位次 / 摘要语料；首次启动会自动建立 RAG 索引。前端、Nginx 反代、健康检查与数据卷均已包含。详见 [docs/deploy.md](docs/deploy.md)。

---

## 4. 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 轻量健康检查（不触发重型初始化） |
| GET | `/health/deep` | 深度检查：真实探测模型 / 搜索 / RAG / 记忆 / checkpointer |
| GET | `/api/v1/meta/options` | 省份、科类、批次、优先策略、起手问题 |
| POST | `/api/v1/chat/stream` | **SSE 流式对话**（主链路） |
| POST | `/api/v1/chat/run` | 一次性对话（非流式） |
| GET | `/api/v1/chat/history` | 会话历史（含摘要与画像） |
| POST | `/api/v1/chat/reset` | 清空指定会话 |
| GET | `/api/v1/chat/profile` | 读取考生画像 |
| GET | `/api/v1/profile` | 读取考生画像（等价入口，前端使用） |
| POST | `/api/v1/admin/login` | 管理员登录（设置 `ADMIN_PASSWORD` 后启用） |
| POST | `/api/v1/admin/logout` | 管理员退出登录 |
| GET | `/api/v1/admin/me` | 当前管理员登录状态 |
| GET | `/api/v1/knowledge/stats` | 知识库状态（后端、分块数、向量维度） |
| GET | `/api/v1/knowledge/search` | 知识库检索调试 |
| POST | `/api/v1/knowledge/ingest` | 灌入本地语料（可 `rebuild`） |
| POST | `/api/v1/knowledge/upload` | 管理端上传 Markdown / 文本（`.md` / `.markdown` / `.txt`）并异步入库 |
| GET | `/api/v1/knowledge/jobs` | 最近上传任务列表 |
| GET | `/api/v1/knowledge/jobs/{job_id}` | 查询上传任务状态 |
| GET | `/api/v1/knowledge/documents` | 知识库文档列表 |
| DELETE | `/api/v1/knowledge/documents/{doc_id}` | 删除知识库文档 |

> `/api/v1/admin/*` 与 `/api/v1/knowledge/*` 中，知识库接口统一要求管理员登录 Cookie（先调用 `POST /api/v1/admin/login`）；对话/画像接口通过设备 Cookie 或 `X-Device-Id` 识别用户。

### 4.1 SSE 事件

`POST /api/v1/chat/stream` 请求体：

```json
{
  "query": "我是湖南美术生，统考235分、文化课480分，想学视觉传达设计",
  "user_id": "u1",
  "thread_id": "t1",
  "tenant_id": "default_tenant",
  "profile": {"province": "湖南", "category": "美术与设计类", "culture_score": 480, "province_score": 235},
  "max_iterations": 2
}
```

响应为 `text/event-stream`，每条 `data: {json}\n\n`：

| type | 载荷 | 说明 |
| --- | --- | --- |
| `status` | `message` | 请求已接收 |
| `route` | `route`、`category`、`reason`、`response_mode`、`router_source`、`router_confidence`、`router_signals` | 意图与答复模式分流结果 |
| `phase` | `node`、`label`、`message`、`index`、`total` | 节点进度（前端时间线） |
| `profile` | `profile`、`missing`、`questions` | 考生画像与追问 |
| `sources` | `channel`、`sources[]` | 检索到的来源（web / local） |
| `recommendation` | `recommendations{chong,wen,bao}`、`summary`、`gaps`、`source` | 结构化志愿建议（仅推荐模式） |
| `answer_delta` | `delta` | finalize 流式正文增量（最终仍以 `final.answer` 为准） |
| `timing` | `node`、`elapsed_ms`、`ok`、`error?` | 单节点耗时（结构化日志同步记录） |
| `final` | `answer`、`route`、`response_mode`、`profile`、`follow_up_questions`、`recommendations`、`sources`、`stats` 等 | 最终结果（字段见 `FINAL_FIELDS`） |
| `error` | `message` | 异常（HTTP 仍为 200） |
| `done` | — | 流结束（显式哨兵，前端据此收尾） |

---

## 5. 存储后端与降级策略

| 能力 | 首选 | 降级顺序 | 切换方式 |
| --- | --- | --- | --- |
| 会话状态（checkpointer） | PostgreSQL | Redis → 内存 | `CHECKPOINTER_BACKEND` = `auto/postgres/redis/memory` |
| 短期记忆 | Redis（list + TTL） | 本地 SQLite | `SHORT_TERM_BACKEND` |
| 长期记忆（画像/事实/任务） | PostgreSQL | 本地 SQLite | `LONG_TERM_BACKEND` |
| 长期记忆语义检索 | Milvus | 本地向量库（SQLite + NumPy） | `ENABLE_MILVUS` + `MILVUS_HOST` |
| 本地知识库 RAG 向量库 | local（SQLite + NumPy，默认） | Qdrant（可选；不可达自动降级 local） | `RAG_BACKEND` + `QDRANT_URL` |
| 向量化 | DashScope `text-embedding-v1`（1536 维），可配置私有/备用 embedding | 关键词检索（中文二元组 + 子串） | `EMBEDDING_MODEL` / `EMBEDDING_BASE_URL` / `EMBEDDING_FALLBACK_*` |
| 联网搜索 | 博查 Bocha | 空结果 + 审计提示 | `WEB_SEARCH_PROVIDER` |

> 主/备 embedding 模型需输出同维度（例如都用 1024 或都用 1536），否则回退后的向量无法复用，会自动降级为关键词检索。

`docker compose -f docker-compose.infra.yml up -d` 可拉起 Milvus + Postgres + Redis（见 `docker-compose.infra.yml`），
在 `.env` 中填容器网络服务名地址（`REDIS_URL=redis://redis:6379/0`、`POSTGRES_DSN=postgresql://art:art123456@postgres:5432/art_mentor`、`MILVUS_HOST=milvus`）后重启后端即自动切换；`GET /health/deep` 会显示**实际生效**的后端。默认 `docker-compose.yml` 只启动应用与 Nginx，不会拉起这些重服务。

---

## 6. 验证与自检

```powershell
# 1) 外部依赖连通性（TCP + 真实调用模型/搜索）
.venv\Scripts\python.exe scripts\check_services.py

# 2) Agent 链路端到端（不启动 HTTP；加 --mock 可完全离线跑通）
.venv\Scripts\python.exe scripts\smoke_agent.py --ingest
.venv\Scripts\python.exe scripts\smoke_agent.py --mock --ingest

# 3) HTTP 接口端到端（需先启动后端）
.venv\Scripts\python.exe scripts\smoke_api.py --base-url http://127.0.0.1:8080
```

`smoke_agent.py` 会校验：运行时初始化、知识库可检索、相关输入走志愿推荐链路、
**并行扇出后每轮只触发一次 `fuse`**、补搜轮次受 `max_iterations` 约束、
冲稳保建议与内部 `sources` 非空、不相关输入走 chitchat 分支且不触发检索、会话历史与画像已持久化；
mock 模式下还会检查最终正文含成绩分析且不含 `[WEB` / `[LOC` 引用或参考资料。

---

## 7. 关键工程设计决策

以下是本项目在实现过程中**刻意做对的几个点**，也是排查问题时最值得先看的地方：

| 设计决策 | 为什么这样做 |
| --- | --- |
| 节点只在 `nodes.py` 实现，由 `runtime.py` 统一装配 | 避免同一套节点逻辑出现多份实现，改一处漏一处 |
| `messages` 使用 `add_messages` reducer | 按消息 ID 合并去重，重复执行不会累积重复消息 |
| 所有 state 字段都在 `VolunteerState` 中声明 | 未声明的键会被 LangGraph 静默忽略，读写「幽灵字段」极难调试 |
| 并行节点共写的字段必须带 reducer | `web_search` 与 `local_rag` 同时写同一键会抛 `InvalidUpdateError` |
| `stop_event` 协作式取消 + 有界队列 + 显式 `done` 哨兵 | 客户端断开后立即停止，不空跑整条链路；队列满时丢弃最旧的进度事件，保证 `final` 必达 |
| `CheckpointerHandle` + lifespan 统一关闭连接 | 数据库连接泄漏在长跑服务里是隐性故障源 |
| 从 checkpointer 读取终态，不重复执行图 | 避免同一会话被跑两遍导致成本翻倍与状态污染 |
| 答复模式 `response_mode` 三层路由 | 规则层 + `qwen-flash` 分类器 + 上下文继承；clarify/chitchat 短路，fuse/recommend/finalize 三重防护避免非推荐模式误出卡片 |
| 引用编号只进内部状态 | 证据池不把 source_id 交给最终回答 prompt，输出层再强制清理，避免 `WEB/LOC` 编号泄漏给用户 |
| 向量化走真实 embedding（维度由模型决定，默认 1536；主备须一致） | 无向量时退化为中文二元组关键词检索，而不是用伪向量硬撑 |
| `MILVUS_COLLECTION`（记忆）与 `RAG_COLLECTION`（知识库）分离 | 两类数据混在一个 collection 会互相污染检索结果 |
| 工具为节点直接调用的普通函数 | 链路可预测、可单测，不依赖模型的 function-calling 行为 |
| `/health/deep` 真实探测依赖 | 轻量 `/health` 通过不代表模型、搜索、向量库真的可用 |
| `ChatTongyi` 显式映射 `model_name` + `model_kwargs` | 按字段名盲目过滤 kwargs 会丢掉模型名，静默回落到默认模型 |

---

## 8. 已知限制与免责声明

- 种子语料（`data/corpus/`，10 份）是为演示与召回链路准备的**参考性内容**，其中分数、位次为**示例数据**；
  真实填报请以省级招生考试机构与院校招生章程公布的当年信息为准。
- 录取概率区间是基于公开规则与检索证据的**估算**，不构成任何录取承诺。
- 湖南投档线、控制线与统考位次由仓库 `docs/*.xlsx` 与官方位次 JSON 构建；**综合分位次为模拟分布（`is_simulated=1`）**，仅供梯度参考，不等于官方录取位次。其他省份/年份数据仍需通过联网检索或自行灌库补充。
- 本地向量库适合数千到数万条分块；RAG 更大规模可启用 Qdrant，长期记忆语义检索可启用 Milvus。
- 本地开发默认端口 8080；Docker 部署由 Nginx 对外提供 `WEB_PORT`（默认 80）。`Redis / Postgres / Milvus / Qdrant` 地址留空时自动走本地降级实现。
