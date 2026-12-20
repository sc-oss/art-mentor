/**
 * 后端 API 客户端：只使用原生 fetch，基址为空串（走 vite 代理）。
 *
 * 注意：`POST /api/v1/chat/stream` 是 POST 请求，因此不能用 EventSource，
 * 必须用 fetch + response.body.getReader() + TextDecoder 手工按 `\n\n` 切分。
 */

import type {
  ChatHistoryResponse,
  ChatRequest,
  ChatRunResponse,
  HealthResponse,
  KnowledgeDeleteResponse,
  KnowledgeDocumentsResponse,
  KnowledgeJob,
  KnowledgeSearchResponse,
  KnowledgeStats,
  MetaOptions,
  ResetThreadResponse,
  StreamEvent,
  UserProfileResponse,
} from '@/types'
import { loadSession } from '@/utils/storage'

/** 后端基址：留空以走 vite 代理 */
export const API_BASE = ''

/**
 * 设备匿名身份：把 localStorage 里持久化的 userId 带给后端。
 * 后端首次会用签名 Cookie 绑定该 ID，之后以 Cookie 为准。
 */
function deviceHeaders(extra: Record<string, string> = {}): Record<string, string> {
  const userId = loadSession().userId
  return userId ? { ...extra, 'X-Device-Id': userId } : extra
}

/** 一次拉取的健康检查超时（毫秒） */
const HEALTH_TIMEOUT_MS = 8000

export class ApiError extends Error {
  status: number

  constructor(message: string, status = 0) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function readError(response: Response): Promise<string> {
  try {
    const text = await response.text()
    if (!text) return `请求失败（HTTP ${response.status}）`
    try {
      const data = JSON.parse(text) as { detail?: unknown; message?: unknown }
      const detail = data.detail ?? data.message
      if (typeof detail === 'string' && detail) return detail
    } catch {
      /* 非 JSON 响应，直接返回文本 */
    }
    return text.slice(0, 400)
  } catch {
    return `请求失败（HTTP ${response.status}）`
  }
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'GET',
    headers: deviceHeaders({ Accept: 'application/json' }),
    credentials: 'include',
    signal,
  })
  if (!response.ok) {
    throw new ApiError(await readError(response), response.status)
  }
  return (await response.json()) as T
}

async function postJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: deviceHeaders({ 'Content-Type': 'application/json', Accept: 'application/json' }),
    credentials: 'include',
    body: JSON.stringify(body),
    signal,
  })
  if (!response.ok) {
    throw new ApiError(await readError(response), response.status)
  }
  return (await response.json()) as T
}

/* ------------------------------------------------------------------ */
/* 1. GET /health                                                      */
/* ------------------------------------------------------------------ */

export async function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), HEALTH_TIMEOUT_MS)
  const onOuterAbort = () => controller.abort()
  signal?.addEventListener('abort', onOuterAbort)
  try {
    const response = await fetch(`${API_BASE}/health`, {
      headers: deviceHeaders({ Accept: 'application/json' }),
      credentials: 'include',
      signal: controller.signal,
    })
    if (!response.ok) {
      throw new ApiError(await readError(response), response.status)
    }
    return (await response.json()) as HealthResponse
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener('abort', onOuterAbort)
  }
}

/* ------------------------------------------------------------------ */
/* 2. GET /api/v1/meta/options                                         */
/* ------------------------------------------------------------------ */

export function fetchOptions(signal?: AbortSignal): Promise<MetaOptions> {
  return getJson<MetaOptions>('/api/v1/meta/options', signal)
}

/* ------------------------------------------------------------------ */
/* 3. SSE：POST /api/v1/chat/stream                                    */
/* ------------------------------------------------------------------ */

export interface StreamHandlers {
  /** 收到任意已解析事件时回调（可选） */
  onEvent?: (event: StreamEvent) => void
  /** {"type":"status","message":"..."} */
  onStatus?: (event: Extract<StreamEvent, { type: 'status' }>) => void
  /** {"type":"route","route":"...","reason":"..."} */
  onRoute?: (event: Extract<StreamEvent, { type: 'route' }>) => void
  /** {"type":"phase","node":"...","message":"...","index":1,"total":8} */
  onPhase?: (event: Extract<StreamEvent, { type: 'phase' }>) => void
  /** {"type":"profile","profile":{...},"missing":[...],"questions":[...]} */
  onProfile?: (event: Extract<StreamEvent, { type: 'profile' }>) => void
  /** {"type":"sources","sources":[...]} */
  onSources?: (event: Extract<StreamEvent, { type: 'sources' }>) => void
  /** {"type":"recommendation","recommendations":{...},"summary":"..."} */
  onRecommendation?: (event: Extract<StreamEvent, { type: 'recommendation' }>) => void
  /** {"type":"answer_delta","delta":"..."} */
  onAnswerDelta?: (event: Extract<StreamEvent, { type: 'answer_delta' }>) => void
  /** {"type":"timing","node":"...","elapsed_ms":123,"ok":true} */
  onTiming?: (event: Extract<StreamEvent, { type: 'timing' }>) => void
  /** {"type":"final","answer":"...","recommendations":{...},"sources":[...]} */
  onFinal?: (event: Extract<StreamEvent, { type: 'final' }>) => void
  /** {"type":"error","message":"..."} */
  onError?: (event: Extract<StreamEvent, { type: 'error' }>) => void
  /** {"type":"done"} */
  onDone?: (event: Extract<StreamEvent, { type: 'done' }>) => void
}

/**
 * 解析单条 SSE 消息块。后端每条形如 `data: {json}\n\n`。
 * 返回 null 表示本块不含可解析事件（例如注释行、心跳）。
 */
export function parseSseBlock(block: string): StreamEvent | null {
  const dataLines: string[] = []
  for (const rawLine of block.split('\n')) {
    const line = rawLine.replace(/\r$/, '')
    if (!line || line.startsWith(':')) continue
    // 兼容 `data: xxx` 与 `data:xxx` 两种写法
    if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''))
    }
  }
  if (dataLines.length === 0) return null
  const jsonText = dataLines.join('\n').trim()
  if (!jsonText || jsonText === '[DONE]') return null
  try {
    return JSON.parse(jsonText) as StreamEvent
  } catch {
    return null
  }
}

function dispatch(event: StreamEvent, handlers: StreamHandlers): void {
  handlers.onEvent?.(event)
  switch (event.type) {
    case 'status':
      handlers.onStatus?.(event)
      break
    case 'route':
      handlers.onRoute?.(event)
      break
    case 'phase':
      handlers.onPhase?.(event)
      break
    case 'profile':
      handlers.onProfile?.(event)
      break
    case 'sources':
      handlers.onSources?.(event)
      break
    case 'recommendation':
      handlers.onRecommendation?.(event)
      break
    case 'answer_delta':
      handlers.onAnswerDelta?.(event)
      break
    case 'timing':
      handlers.onTiming?.(event)
      break
    case 'final':
      handlers.onFinal?.(event)
      break
    case 'error':
      handlers.onError?.(event)
      break
    case 'done':
      handlers.onDone?.(event)
      break
    default:
      break
  }
}

/**
 * 以 SSE 方式发起对话。内部处理跨 chunk 的半条消息（保留 buffer）。
 * 调用方可通过 signal（通常来自 AbortController）中途停止生成。
 */
export async function streamChat(
  payload: ChatRequest,
  handlers: StreamHandlers = {},
  signal?: AbortSignal,
): Promise<void> {
  const response = await fetch(`${API_BASE}/api/v1/chat/stream`, {
    method: 'POST',
    headers: deviceHeaders({ 'Content-Type': 'application/json', Accept: 'text/event-stream' }),
    credentials: 'include',
    body: JSON.stringify(payload),
    signal,
  })

  if (!response.ok) {
    throw new ApiError(await readError(response), response.status)
  }
  if (!response.body) {
    throw new ApiError('当前浏览器不支持流式响应')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let finished = false

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // SSE 以空行分隔消息；跨 chunk 的半条消息保留在 buffer 中
      const blocks = buffer.split('\n\n')
      buffer = blocks.pop() ?? ''

      for (const block of blocks) {
        const event = parseSseBlock(block)
        if (!event) continue
        dispatch(event, handlers)
        if (event.type === 'error' || event.type === 'done') {
          finished = true
        }
      }

      if (finished) break
    }

    // 冲刷剩余内容（后端最后一条事件可能没有结尾空行）
    buffer += decoder.decode()
    if (buffer.trim()) {
      const event = parseSseBlock(buffer)
      if (event) dispatch(event, handlers)
    }
  } finally {
    try {
      await reader.cancel()
    } catch {
      /* 流已结束或被中断，忽略 */
    }
  }
}

/* ------------------------------------------------------------------ */
/* 4. POST /api/v1/chat/run（一次性返回）                               */
/* ------------------------------------------------------------------ */

export function runChat(payload: ChatRequest, signal?: AbortSignal): Promise<ChatRunResponse> {
  return postJson<ChatRunResponse>('/api/v1/chat/run', payload, signal)
}

/* ------------------------------------------------------------------ */
/* 5. GET /api/v1/chat/history                                         */
/* ------------------------------------------------------------------ */

export function fetchHistory(
  threadId: string,
  userId: string,
  limit = 50,
  signal?: AbortSignal,
): Promise<ChatHistoryResponse> {
  const params = new URLSearchParams({
    thread_id: threadId,
    user_id: userId,
    limit: String(limit),
  })
  return getJson<ChatHistoryResponse>(`/api/v1/chat/history?${params.toString()}`, signal)
}

/* ------------------------------------------------------------------ */
/* 6. POST /api/v1/chat/reset                                          */
/* ------------------------------------------------------------------ */

export function resetThread(
  threadId: string,
  userId: string,
  signal?: AbortSignal,
): Promise<ResetThreadResponse> {
  return postJson<ResetThreadResponse>(
    '/api/v1/chat/reset',
    { thread_id: threadId, user_id: userId },
    signal,
  )
}

/* ------------------------------------------------------------------ */
/* 7. GET /api/v1/knowledge/stats                                      */
/* ------------------------------------------------------------------ */

export function fetchKnowledgeStats(signal?: AbortSignal): Promise<KnowledgeStats> {
  return getJson<KnowledgeStats>('/api/v1/knowledge/stats', signal)
}

/* ------------------------------------------------------------------ */
/* 8. GET /api/v1/knowledge/search?q=综合分&k=5                          */
/* ------------------------------------------------------------------ */

export function searchKnowledge(
  q: string,
  k = 5,
  signal?: AbortSignal,
): Promise<KnowledgeSearchResponse> {
  const params = new URLSearchParams({ q, k: String(k) })
  return getJson<KnowledgeSearchResponse>(`/api/v1/knowledge/search?${params.toString()}`, signal)
}

/* ------------------------------------------------------------------ */
/* 8b. 管理端：上传灌库 / 任务 / 文档                                   */
/* ------------------------------------------------------------------ */

/** 上传文档（multipart/form-data）：不要手动设置 Content-Type，交给浏览器带 boundary。 */
export async function uploadKnowledge(
  formData: FormData,
  signal?: AbortSignal,
): Promise<KnowledgeJob> {
  const response = await fetch(`${API_BASE}/api/v1/knowledge/upload`, {
    method: 'POST',
    headers: deviceHeaders({ Accept: 'application/json' }),
    credentials: 'include',
    body: formData,
    signal,
  })
  if (!response.ok) {
    throw new ApiError(await readError(response), response.status)
  }
  return (await response.json()) as KnowledgeJob
}

export function fetchKnowledgeJobs(
  limit = 20,
  signal?: AbortSignal,
): Promise<KnowledgeJob[]> {
  const params = new URLSearchParams({ limit: String(limit) })
  return getJson<KnowledgeJob[]>(`/api/v1/knowledge/jobs?${params.toString()}`, signal)
}

export function fetchKnowledgeJob(jobId: string, signal?: AbortSignal): Promise<KnowledgeJob> {
  return getJson<KnowledgeJob>(
    `/api/v1/knowledge/jobs/${encodeURIComponent(jobId)}`,
    signal,
  )
}

export function fetchKnowledgeDocuments(
  signal?: AbortSignal,
): Promise<KnowledgeDocumentsResponse> {
  return getJson<KnowledgeDocumentsResponse>('/api/v1/knowledge/documents', signal)
}

export async function deleteKnowledgeDocument(
  docId: string,
  signal?: AbortSignal,
): Promise<KnowledgeDeleteResponse> {
  const response = await fetch(
    `${API_BASE}/api/v1/knowledge/documents/${encodeURIComponent(docId)}`,
    {
      method: 'DELETE',
      headers: deviceHeaders({ Accept: 'application/json' }),
      credentials: 'include',
      signal,
    },
  )
  if (!response.ok) {
    throw new ApiError(await readError(response), response.status)
  }
  return (await response.json()) as KnowledgeDeleteResponse
}

/* ------------------------------------------------------------------ */
/* 8c. 管理员登录                                                       */
/* ------------------------------------------------------------------ */

export interface AdminMeResponse {
  authenticated: boolean
  username: string
}

export interface AdminLoginResponse {
  ok: boolean
  username: string
}

export function fetchAdminMe(signal?: AbortSignal): Promise<AdminMeResponse> {
  return getJson<AdminMeResponse>('/api/v1/admin/me', signal)
}

export function adminLogin(
  username: string,
  password: string,
  signal?: AbortSignal,
): Promise<AdminLoginResponse> {
  return postJson<AdminLoginResponse>('/api/v1/admin/login', { username, password }, signal)
}

export function adminLogout(signal?: AbortSignal): Promise<{ ok: boolean }> {
  return postJson<{ ok: boolean }>('/api/v1/admin/logout', {}, signal)
}

/* ------------------------------------------------------------------ */
/* 9. GET /api/v1/profile?user_id=u1                                   */
/* ------------------------------------------------------------------ */

export function fetchProfile(userId: string, signal?: AbortSignal): Promise<UserProfileResponse> {
  const params = new URLSearchParams({ user_id: userId })
  return getJson<UserProfileResponse>(`/api/v1/profile?${params.toString()}`, signal)
}
