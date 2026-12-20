/**
 * 与后端（art-mentor-backend）HTTP / SSE 契约一一对应的类型定义。
 * 后端基址为空串（由 vite 代理 /api 与 /health 到 http://127.0.0.1:8000）。
 */

/* ------------------------------------------------------------------ */
/* 1. GET /health                                                      */
/* ------------------------------------------------------------------ */

export interface HealthDependency {
  ok: boolean
  [key: string]: unknown
}

export interface HealthResponse {
  status: string
  service: string
  version: string
  dependencies: {
    llm?: { ok: boolean; provider?: string; model?: string }
    search?: { ok: boolean; provider?: string }
    rag?: { ok: boolean; backend?: string; chunks?: number }
    memory?: { ok: boolean; short_term?: string; long_term?: string }
    checkpointer?: string
  }
}

/* ------------------------------------------------------------------ */
/* 2. GET /api/v1/meta/options                                         */
/* ------------------------------------------------------------------ */

export interface MetaOptions {
  provinces: string[]
  exam_categories: string[]
  stages: string[]
  priorities: string[]
  starter_prompts: string[]
}

/* ------------------------------------------------------------------ */
/* 考生画像                                                            */
/* ------------------------------------------------------------------ */

export interface StudentProfile {
  province?: string
  /** 科类，对应 options.exam_categories */
  category?: string
  /** 文化课分数 */
  culture_score?: number | null
  /** 省统考分数 */
  province_score?: number | null
  /** 全省位次 */
  rank?: number | null
  preferred_majors?: string[]
  preferred_cities?: string[]
  /** 优先策略，对应 options.priorities */
  priority?: string
  [key: string]: unknown
}

/* ------------------------------------------------------------------ */
/* 来源引用                                                            */
/* ------------------------------------------------------------------ */

export type SourceType = 'web' | 'local'

export interface SourceItem {
  source_id: string
  title: string
  /** local 类型为空串 */
  url: string
  /** local 类型为文件名 */
  domain: string
  source_type: SourceType | string
  snippet: string
  [key: string]: unknown
}

/* ------------------------------------------------------------------ */
/* 志愿推荐                                                            */
/* ------------------------------------------------------------------ */

export interface RecommendationItem {
  college: string
  major: string
  stage: string
  /** 参考分数 / 位次，例如「综合分 71.2 / 位次 8200」 */
  refer_score: string
  /** 录取概率，例如「30%-45%」 */
  probability: string
  reason: string
  risk: string
  [key: string]: unknown
}

/** 冲 / 稳 / 保 */
export interface Recommendations {
  chong: RecommendationItem[]
  wen: RecommendationItem[]
  bao: RecommendationItem[]
  [key: string]: RecommendationItem[] | unknown
}

export type RecommendationBucket = 'chong' | 'wen' | 'bao'

export interface RecommendationPayload {
  recommendations: Recommendations
  summary?: string
}

/* ------------------------------------------------------------------ */
/* 会话消息（GET /api/v1/chat/history）                                 */
/* ------------------------------------------------------------------ */

export type ChatRole = 'user' | 'assistant' | 'system' | 'status'

export interface HistoryMessage {
  role: ChatRole | string
  content: string
  created_at?: string
  /** 助手消息的推荐卡片（历史回放） */
  recommendations?: Recommendations
  summary?: string
}

export interface ChatHistoryResponse {
  thread_id: string
  user_id: string
  summary: string
  messages: HistoryMessage[]
  profile: StudentProfile
}

export interface ResetThreadResponse {
  thread_id: string
  cleared: boolean
}

/* ------------------------------------------------------------------ */
/* 知识库                                                              */
/* ------------------------------------------------------------------ */

export interface KnowledgeStats {
  backend: string
  engine?: string
  retrieval_mode?: string
  vector_store?: string
  collection: string
  documents: number
  chunks: number
  vectorized?: number
  qdrant_points?: number
  embedding_model: string
  store_embedding_model?: string
  embedding_fallback_base_url?: string
  dim: number
  embedding_ok?: boolean
  available: boolean
  last_error?: string
}

export interface KnowledgeSearchResult {
  source_id: string
  doc_id: string
  title: string
  snippet: string
  score: number
  metadata: Record<string, unknown>
}

export interface KnowledgeSearchResponse {
  query: string
  results: KnowledgeSearchResult[]
}

export interface KnowledgeJob {
  job_id: string
  status: 'queued' | 'running' | 'done' | 'failed' | string
  stage: string
  progress: number
  message: string
  doc_id: string
  file_name: string
  title: string
  chunks: number
  error: string
  warning: string
  created_at: string
  started_at: string
  finished_at: string
  metadata: Record<string, unknown>
}

export interface KnowledgeDocumentItem {
  doc_id: string
  title: string
  source: string
  chunks: number
  vectorized: number
  created_at: string
  metadata: Record<string, unknown>
}

export interface KnowledgeDocumentsResponse {
  documents: KnowledgeDocumentItem[]
  total: number
}

export interface KnowledgeDeleteResponse {
  found: boolean
  doc_id: string
  title: string
  source: string
  chunks: number
  qdrant_deleted: boolean
  files_deleted: string[]
  error: string
}

/* ------------------------------------------------------------------ */
/* POST /api/v1/chat/stream 与 /api/v1/chat/run 请求体                  */
/* ------------------------------------------------------------------ */

export interface ChatRequest {
  query: string
  user_id: string
  thread_id: string
  tenant_id: string
  /** 可选，字段都可缺省 */
  profile?: StudentProfile
  max_iterations?: number
}

/* ------------------------------------------------------------------ */
/* SSE 事件                                                            */
/* ------------------------------------------------------------------ */

export type StreamEventType =
  | 'status'
  | 'route'
  | 'phase'
  | 'profile'
  | 'sources'
  | 'recommendation'
  | 'answer_delta'
  | 'timing'
  | 'final'
  | 'error'
  | 'done'

/** 阶段节点名（后端 SSE phase 事件的 node 字段） */
export type PhaseNode =
  | 'intent'
  | 'profile'
  | 'plan'
  | 'web_search'
  | 'local_rag'
  | 'fuse'
  | 'recommend'
  | 'finalize'
  | 'reflect'
  | 'chitchat'
  | 'clarify'

export interface StatusEvent {
  type: 'status'
  message: string
}

export interface RouteEvent {
  type: 'route'
  route: 'volunteer' | 'chitchat'
  reason: string
  category?: string
  /** recommend | consult | followup | clarify | chitchat */
  response_mode?: string
  /** 路由来源：rule / llm / context */
  router_source?: string
  router_confidence?: number
  router_signals?: string[]
}

export interface PhaseEvent {
  type: 'phase'
  node: PhaseNode | string
  message: string
  index: number
  total: number
}

export interface ProfileEvent {
  type: 'profile'
  profile: StudentProfile
  missing: string[]
  questions: string[]
}

export interface SourcesEvent {
  type: 'sources'
  sources: SourceItem[]
}

export interface RecommendationEvent {
  type: 'recommendation'
  recommendations: Recommendations
  summary: string
}

/** finalize 流式正文增量 */
export interface AnswerDeltaEvent {
  type: 'answer_delta'
  delta: string
}

/** 节点耗时/失败（SSE timing 事件） */
export interface TimingEvent {
  type: 'timing'
  node: string
  elapsed_ms: number
  ok: boolean
  thread_id?: string
  route?: string
  error?: string
}

export interface ChatStats {
  web_hits?: number
  local_hits?: number
  iterations?: number
  [key: string]: unknown
}

export interface FinalEvent {
  type: 'final'
  answer: string
  route: 'volunteer' | 'chitchat' | string
  response_mode?: 'recommend' | 'consult' | 'followup' | 'clarify' | 'chitchat' | string
  follow_up_questions?: string[]
  thread_id: string
  user_id: string
  profile: StudentProfile
  recommendations: Recommendations
  sources: SourceItem[]
  stats: ChatStats
}

export interface ErrorEvent {
  type: 'error'
  message: string
}

export interface DoneEvent {
  type: 'done'
}

export type StreamEvent =
  | StatusEvent
  | RouteEvent
  | PhaseEvent
  | ProfileEvent
  | SourcesEvent
  | RecommendationEvent
  | AnswerDeltaEvent
  | TimingEvent
  | FinalEvent
  | ErrorEvent
  | DoneEvent

/** 兜底：后端新增事件类型时不至于解析失败 */
export interface UnknownStreamEvent {
  type: string
  [key: string]: unknown
}

/* ------------------------------------------------------------------ */
/* POST /api/v1/chat/run 响应                                          */
/* ------------------------------------------------------------------ */

export interface ChatRunResponse {
  query: string
  thread_id: string
  user_id: string
  route: 'volunteer' | 'chitchat' | string
  answer: string
  profile: StudentProfile
  recommendations: Recommendations
  sources: SourceItem[]
  stats: ChatStats
}

/* ------------------------------------------------------------------ */
/* GET /api/v1/profile                                                 */
/* ------------------------------------------------------------------ */

export interface UserProfileResponse {
  user_id: string
  profile: StudentProfile
}

/* ------------------------------------------------------------------ */
/* 前端本地使用的 UI 类型                                              */
/* ------------------------------------------------------------------ */

export interface UiMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  createdAt: string
  sources?: SourceItem[]
  recommendations?: Recommendations
  summary?: string
  stats?: ChatStats
  route?: string
  error?: boolean
}

/** SSE phase 节点的中文名映射 */
export const PHASE_LABELS: Record<string, string> = {
  intent: '意图识别',
  profile: '考生画像',
  plan: '检索规划',
  web_search: '联网检索',
  local_rag: '知识库检索',
  fuse: '证据融合',
  recommend: '志愿推荐',
  finalize: '撰写建议',
  reflect: '补充检索',
  chitchat: '自由对话',
  clarify: '需求确认',
}

/** 客户端兜底选项（后端 /meta/options 不可用时使用） */
export const FALLBACK_OPTIONS: MetaOptions = {
  provinces: ['北京', '天津', '河北', '河南', '山东', '江苏', '浙江', '广东', '四川', '湖北', '湖南'],
  exam_categories: [
    '美术与设计类',
    '音乐类',
    '舞蹈类',
    '表(导)演类',
    '播音与主持类',
    '书法类',
  ],
  stages: ['本科提前批', '本科批', '专科批'],
  priorities: ['院校层次优先', '专业优先', '城市优先', '性价比优先', '录取概率优先'],
  starter_prompts: [
    '我是湖南美术生，统考235分、文化课480分，想学视觉传达设计，帮我推荐院校',
    '湖南美术与设计类考生，文化课420分、统考235分，怎么设置冲稳保梯度？',
    '湖南美术与设计类的综合分是怎么折算的？文化课和专业课各占多少？',
    '我是湖南美术生，想报考中国美术学院，需要什么条件？',
  ],
}

/** 冲 / 稳 / 保 的展示元数据 */
export const BUCKET_META: Array<{
  key: RecommendationBucket
  label: string
  hint: string
  tone: string
}> = [
  { key: 'chong', label: '冲', hint: '录取概率偏低，值得一试', tone: 'chong' },
  { key: 'wen', label: '稳', hint: '与自身分数位次基本匹配', tone: 'wen' },
  { key: 'bao', label: '保', hint: '录取概率较高，用于兜底', tone: 'bao' },
]

/** 画像字段缺省时用于「缺失提示」的中文名 */
export const PROFILE_FIELD_LABELS: Record<string, string> = {
  province: '省份',
  category: '科类',
  culture_score: '文化分',
  province_score: '统考分',
  rank: '位次',
  preferred_majors: '意向专业',
  preferred_cities: '意向城市',
  priority: '优先策略',
}

export const STORAGE_KEYS = {
  profile: 'art-mentor:profile',
  session: 'art-mentor:session',
} as const
