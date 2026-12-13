# art-mentor 学习与改造路线

> 这份文档是给你（人）看的，不是给 agent 看的。目标是：**先能跑、再能改、改完能验证**。
> 配套：`README.md`（是什么）、`docs/architecture.md`（怎么运转）、本文件（怎么学、怎么改）。

---

## 0. 先建立"能自己验证"的闭环（最重要，别跳过）

改造别人的代码，最大的风险不是改错，而是**改错了不知道**。这个项目自带了可执行的验证网，先把它们跑通，
后面每一步改动都有安全网：

```powershell
cd D:\projects\AI\art-mentor

# 1) 完全离线跑通整条 Agent 链路（不花 token、不联网）——用它做日常回归最快
.venv\Scripts\python.exe scripts\smoke_agent.py --mock --ingest

# 2) 真实模型 + 真实联网（慢，约 3-6 分钟，会花钱）
.venv\Scripts\python.exe scripts\smoke_agent.py

# 3) 启后端 + 跑接口回归
.venv\Scripts\python.exe main.py --port 8080          # 终端 A
.venv\Scripts\python.exe scripts\smoke_api.py         # 终端 B
```

**判断标准**：`--mock` 必须 **16/16 通过**；真实模型 **15/15 通过**；接口 **25/25 通过**。
只要这三个数字不掉，你的改动就是安全的。

> 为什么这条排第一：我自己在这个项目上改了 6 处代码，其中 3 个真 bug（并发写 state 崩溃、
> 检索结果缺字段、SSE 结束事件丢失）**全都是靠这些脚本抓出来的**，不是靠肉眼读代码。

---

## 1. 读懂骨架：按"数据流"读，不要按目录读

### 1.1 一条消息的完整旅程（记住这张图，代码就通了）

```
你在前端输入一句话
   │  front/src/components/Composer.vue      回车触发
   │  front/src/api/client.ts                fetch POST，手工解析 SSE
   ▼
POST /api/v1/chat/stream
   │  app/backend/router/chat_router.py      薄：校验入参、包一层 SSE 文本
   ▼
ChatService.stream_events()                  app/backend/service/chat_service.py
   │  开一个工作线程跑同步图；用 asyncio.Queue 把事件桥回事件循环
   │  客户端断开 → stop_event.set() 协作式取消
   ▼
AgentRuntime.stream()                        app/agent/runtime.py
   │  组装初始状态（含记忆上下文）→ graph.stream(stream_mode="updates")
   ▼
LangGraph 10 个节点                          app/agent/graph.py + nodes.py
   │  intent → profile → plan → (web_search ∥ local_rag) → fuse → recommend → finalize
   ▼
每个节点写完 state，LangGraph 回吐一次 update
   │  emit({"type": "phase"|"sources"|"recommendation"|"final", ...})
   ▼
SSE 文本流 → 前端 dispatch → 各组件更新
```

### 1.2 按顺序读这 5 个文件（约 900 行，一小时能读完）

| 顺序 | 文件 | 读的时候问自己 |
| --- | --- | --- |
| 1 | [main.py](main.py) | 服务怎么起来的？端口从哪来？ |
| 2 | [app_main.py](app/app_main.py) | 路由挂在哪？CORS 白名单？lifespan 里关了什么？ |
| 3 | [chat_service.py](app/backend/service/chat_service.py) | 同步的图怎么变成异步事件流？断开时怎么取消？ |
| 4 | [graph.py](app/agent/graph.py) | 节点怎么连？条件边判断什么？哪里并行、哪里汇聚？ |
| 5 | [runtime.py](app/agent/runtime.py) | 图、记忆、RAG、checkpointer 谁装配谁？ |

**读完这 5 个，你已经能改大部分需求了**，因为剩下的都是"往节点里塞逻辑"。

### 1.3 状态是全局唯一的真相

[node.py](app/agent/nodes.py) 里所有节点读写的是同一个 [state.py](app/agent/state.py) 的 `VolunteerState`。

```python
class VolunteerState(TypedDict, total=False):
    query: str                      # 输入
    route: str                      # intent 写的：volunteer / chitchat
    profile: Dict                   # profile 写的：考生画像
    search_plan: List[Dict]         # plan 写的：检索计划
    web_evidence / local_evidence   # 两个检索节点写
    evidence_pool / source_index    # fuse 写的
    recommendations: Dict           # recommend 写的：冲稳保
    answer: str                     # finalize 写的
    iteration / max_iterations      # 循环控制
```

**两条铁律**（踩过坑的）：
1. 节点只能返回**自己负责的键**，别越界写。
2. 只要两个节点在**同一个 superstep**（并行）都会写同一个键，该键**必须带 reducer**，
   否则 LangGraph 直接抛 `InvalidUpdateError` 把整张图搞崩。本项目里 `retrieval_stats` 用
   `merge_dicts`、`phase` 用 `last_str`，就是为此。

---

## 2. 五条改造路线（按上手难度排序）

每条路线都给你：**改哪个文件 → 具体怎么做 → 怎么验证**。

### 路线 A｜换人设、换话术（零风险，第一天就能做）

**改**：[prompts.py](app/agent/prompts.py)（223 行，纯字符串）

- 每个提示词第一行是 `【任务:xxx】` 标签，节点靠它选提示词，**别删这行**（Mock 模型也靠它分流）。
- 想改推荐口径（比如"每档必须给 5 条""必须写清学费"）→ 改 `RECOMMEND_SYSTEM`。
- 想改合规话术 → 改 `ROLE_PREAMBLE`，所有节点共用。
- 想改答复结构（几个小节、要不要表格）→ 改 `FINALIZE_SYSTEM`。

**验证**：`.venv\Scripts\python.exe scripts\smoke_agent.py --mock --ingest`
（Mock 会按标签返回固定样例，能确认链路没断；话术效果用真实模型跑一遍看。）

> 注意：Mock 的示例输出写死在 [llm.py](app/agent/llm.py) 的 `_MOCK_RESPONSES` 里，
> 如果你想用 Mock 验证新话术，得同步更新那里的样例。

### 路线 B｜改输出结构与前端展示（最常见的需求）

场景：你想在志愿卡上多加一个字段，比如"近三年录取位次"。

1. **后端产出**：在 [nodes.py](app/agent/nodes.py) 的 `recommend()` 里，往每条推荐多加一个键
   （比如 `"rank_history"`）。同时在 `prompts.py` 的 `RECOMMEND_SYSTEM` 里要求模型输出该字段。
2. **契约**：在 [app/backend/schemas/chat.py](app/backend/schemas/chat.py) 的 `RecommendationItem`
   里加上同名字段（Pydantic 会过滤未声明的字段，**不加就传不出去**）。
3. **前端类型**：[front/src/types.ts](front/src/types.ts) 里 `RecommendationItem` 加同名字段。
4. **前端渲染**：[RecommendationPanel.vue](front/src/components/RecommendationPanel.vue) 里显示它。

**验证**：接口回归 `scripts\smoke_api.py` + 用 Playwright MCP 打开页面截图确认渲染。

> 这就是"接口契约"路线：**加了字段要四边同步**（节点 → schema → TS 类型 → 组件）。
> 只改一边不会报错，只会静默丢数据——这是最容易浪费半小时的坑。

### 路线 C｜换/加数据源（检索层）

**改**：[tools.py](app/agent/tools.py)

- 现在是博查（`bocha_search`）。换成 Tavily/Serper：照着 `bocha_search` 写一个新函数，
  返回**统一结构** `{title, url, snippet, domain, published_at, provider}`，
  然后在 `web_search()` 里按 `config.web_search_provider` 分流即可。节点层完全不用动。
- 加本地数据源（比如你自己的 Excel 分数线表）：写个脚本解析成
  `{doc_id, title, source, content, metadata}`，调用 `rag.ingest_documents()` 灌进本地向量库，
  参考 [rag/ingest.py](app/agent/rag/ingest.py)。

**验证**：`scripts\check_services.py --only http`（验证新搜索源通不通）；
`scripts\smoke_agent.py --ingest`（验证检索有结果）。

### 路线 D｜加一个节点（进阶，理解 LangGraph 的关键一步）

举例：加一个"志愿风险复核"节点，在 `recommend` 之后、`finalize` 之前检查有没有违反政策的地方。

1. [state.py](app/agent/state.py)：加字段 `risk_review: str`（若它会被并行节点写，记得加 reducer）。
2. [nodes.py](app/agent/nodes.py)：写一个方法，签名固定为
   `def risk_review(self, state: VolunteerState, config=None) -> Dict[str, Any]`，
   返回你更新的键。照抄现有节点的 `self._call(...)` / `self._phase(...)` 用法即可。
3. [graph.py](app/agent/graph.py)：`workflow.add_node("risk_review", nodes.risk_review)`，
   然后把 `fuse → recommend` 改成 `fuse → recommend → risk_review → finalize`。
4. [prompts.py](app/agent/prompts.py)：加 `RISK_REVIEW_SYSTEM`，并把 `"risk_review"` 注册进 `PROMPTS`。
5. 前端想显示进度：[types.ts](front/src/types.ts) 的 `PHASE_LABELS` 加中文名。

**验证**：`scripts\smoke_agent.py --mock`。特别注意 `fuse` 那类**并行汇聚点**的执行次数断言，
加节点后如果 `--mock` 的"每轮只触发一次 fuse"这条挂了，说明你把边接错了。

### 路线 E｜接真实生产存储（Milvus + Postgres + Redis）

现在是本地降级实现（SQLite + 本地向量库 + 内存 checkpointer）。切换步骤：

1. 起服务：`docker compose up -d`（Milvus + Postgres + Redis + MinIO + etcd）
2. 填 [.env.example](.env.example) 里的三个地址到 `.env`：
   `REDIS_URL` / `POSTGRES_DSN` / `MILVUS_HOST`
3. 重启后端，然后 **`GET /health/deep`** 确认实际生效的后端变了。
4. 重新灌库（Milvus 是另一个库）：`python -m app.agent.rag.ingest --rebuild`

适配器代码已经在 [memory/backends.py](app/agent/memory/backends.py)、[checkpointer.py](app/agent/checkpointer.py)、
[rag/core.py](app/agent/rag/core.py) 里写好了，**不需要改代码**，改配置就行。
这套设计的意义是：本地开发用降级实现零依赖，上线换配置即可。

---

## 3. 调试手册（改崩了照着查）

| 现象 | 先看哪里 | 常见原因 |
| --- | --- | --- |
| 前端一直转圈，没结果 | 后端终端日志 | 模型/搜索 Key 失效；`/health/deep` 看依赖状态 |
| `InvalidUpdateError: Can receive only one value per step` | state.py 与并行节点 | 并行节点共写的键没加 reducer |
| 回答里没有新加的字段 | schemas/chat.py | Pydantic 响应模型没声明该字段，被静默过滤 |
| 前端收到事件但界面没反应 | front/src/App.vue 的 dispatch | 事件 type 拼写与 `types.ts` 联合类型不一致 |
| 检索一条都没有 | `scripts\check_services.py` | 博查额度/Key；或知识库没灌（跑 ingest） |
| SSE 中途断掉 | 浏览器控制台 + 后端日志「客户端断开」 | 通常是**你改了 front/ 下的文件**触发 Vite 刷新，把连接打断了 |
| 模型报 `KeyError: 'request'` | .env 的 MODEL | 模型名没开通/无权限，DashScope 把错误掩盖了 |

**日志级别**：`.env` 里 `LOG_LEVEL=DEBUG`，或跑脚本时加 `--verbose`。

---

## 4. 四周路线图（每天 1-2 小时）

**第 1 周｜跑起来 + 读懂**
- Day 1：跑通三个自检脚本，记下三个通过数（你的"基线"）
- Day 2：读 1.2 节的 5 个文件，在脑子里跑一遍 1.1 的时序
- Day 3：做路线 A（改话术），跑 `--mock` 回归
- Day 4：用 `/docs` 逐个接口点一遍，理解请求/响应
- Day 5：前端 `npm run dev`，用浏览器 DevTools 看 SSE 每一条事件
- 周末：把 `/health/deep` 的输出读懂，知道每个依赖挂了会怎样

**第 2 周｜小改造**
- 做路线 B 两次（加一个展示字段、改一次卡片布局）
- 做路线 C 一次（换个搜索源，或灌一批自己的数据）
- 每天改完必跑 `--mock` 回归

**第 3 周｜动结构**
- 做路线 D（加一个节点），理解 superstep 与汇聚
- 给新节点补一条自检断言
- 试着手改 `max_iterations`、`rag_top_k`，观察回答变化（这是最直观的调参体验）

**第 4 周｜走向生产**
- 路线 E：起 docker，切真实存储，`/health/deep` 验收
- 补语料：把真实招生章程/分数线灌进知识库
- 想清楚三件事：鉴权（现在**没有登录**）、限流、成本（每次对话 5-10 次模型调用）

---

## 5. 当前已知的短板（改造优先级建议）

按"影响真实可用性"排序：

1. **没有鉴权**：接口裸奔，`user_id` / `thread_id` 全靠前端传，任何人都能读别人的会话历史。
   上线前必须加（最简单的做法：一个 API Key 中间件 + 从 token 推导 user_id）。
2. **没有 token 级流式**：现在是**节点级**事件流，`finalize` 那一大段是一次性吐出来的。
   要做"打字机效果"，得在 `finalize` 节点改用 `model.astream()` 并新增 `token` 事件类型。
3. **一轮对话 5-10 次模型调用**：intent/profile/plan/evidence×N/fuse/recommend/finalize。
   想省钱：把 intent 完全交给规则（`rule_intent` 已经写好了，够用）、把 evidence 整理合并进 fuse。
4. **位次法缺权威数据**：系统没有内置一分一段表，只能靠联网搜。真要用于填报，
   必须把各省考试院的官方数据灌进知识库。
5. **checkpointer 是内存的**：重启后 LangGraph 的会话状态丢失（会话历史还在 SQLite 里）。
   多轮上下文靠 `short_term` 记忆撑着。想持久化就切 Postgres（路线 E）。
6. **单机单进程**：`ChatService` 是进程级单例，图共享；多 worker 部署要重新设计会话隔离。

---

## 6. 改造前必做的三件小事

```powershell
# 1) 建 git 仓库（现在没有版本控制，改坏了回不去）
cd D:\projects\AI\art-mentor
git init && git add -A && git commit -m "初始版本：可运行的 art-mentor"

# 2) 记住基线通过数（改完要对比）
.venv\Scripts\python.exe scripts\smoke_agent.py --mock --ingest   # 应 16/16

# 3) 备份你调好的 DSH 配置（与本项目无关，但同样只有一份）
Copy-Item C:\Users\kingp\.dsh\profiles\web\cordis.patch.yml C:\Users\kingp\.dsh\profiles\web\cordis.patch.yml.bak
```

> 第 1 条尤其重要：这个项目是我先生成的，**没有 git 历史**。你要动它，先给个回滚点。

---

## 7. 学习资源（精准到"你需要哪一部分"）

- **LangGraph**：重点是 `StateGraph`、`add_conditional_edges`、**reducer/Annotated**（本项目踩坑点）、
  `stream_mode="updates"`、`checkpointer`。官方文档搜这四个关键词即可，不用通读。
- **FastAPI**：`StreamingResponse` + `media_type="text/event-stream"`、`Depends` 单例、
  `lifespan`。看 [chat_router.py](app/backend/router/chat_router.py) 50 行就够。
- **SSE 协议**：只要记住 `data: {json}\n\n` 这个格式和"POST 请求不能用 EventSource"。
- **Vue 3 `<script setup>`**：`ref` / `computed` / `onMounted`、`v-for`、组件 `props`/`emit`。
  看 [App.vue](front/src/App.vue) 就是完整范例。
- **RAG 基础**：切分 → 向量化 → 向量检索 → 拼进提示词。四个词，看
  [rag/core.py](app/agent/rag/core.py) 里的 `ingest_paths` 与 `search` 两个方法。
