<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { ApiError, fetchHealth, fetchHistory, fetchOptions, resetThread, streamChat } from '@/api/client'
import ChatSidebar from '@/components/ChatSidebar.vue'
import Composer from '@/components/Composer.vue'
import FollowUpChips from '@/components/FollowUpChips.vue'
import MessageBubble from '@/components/MessageBubble.vue'
import PhaseTimeline from '@/components/PhaseTimeline.vue'
import SourceList from '@/components/SourceList.vue'
import type {
  ChatHistoryResponse,
  HealthResponse,
  Recommendations,
  SourceItem,
  StudentProfile,
  UiMessage,
} from '@/types'
import { FALLBACK_OPTIONS, PROFILE_FIELD_LABELS } from '@/types'
import {
  draftToProfile,
  loadProfileDraft,
  loadSession,
  mergeProfileIntoDraft,
  saveProfileDraft,
  saveSession,
} from '@/utils/storage'
import type { ProfileDraft, SessionDraft } from '@/utils/storage'

/* ------------------------------------------------------------------ */
/* 本地状态                                                            */
/* ------------------------------------------------------------------ */

const TENANT_ID = 'default_tenant'
const MAX_ITERATIONS = 2
const CITE_HIGHLIGHT_MS = 2600

const session = ref<SessionDraft>(loadSession())
const profileDraft = ref<ProfileDraft>(loadProfileDraft())

const messages = ref<UiMessage[]>([])
const composerText = ref('')
const streaming = ref(false)
const errorMessage = ref('')
const health = ref<HealthResponse | null>(null)
const healthError = ref('')
const sidebarOpen = ref(false)
const activeCite = ref('')

const starterPrompts = ref<string[]>([...FALLBACK_OPTIONS.starter_prompts])

const visitedPhases = ref<string[]>([])
const currentPhase = ref('')
const phaseMessage = ref('')
const timelineVisible = ref(false)
const phaseIndex = ref(0)
const phaseTotal = ref(0)

const followUps = ref<string[]>([])

let abortController: AbortController | null = null
let citeTimer: number | null = null
let messageSeq = 0

/** 每条消息的 SourceList 实例，用于引用点击时滚动 + 高亮 */
const sourceRefs = new Map<string, InstanceType<typeof SourceList>>()

const messageListRef = ref<HTMLElement | null>(null)
const composerRef = ref<InstanceType<typeof Composer> | null>(null)

/* ------------------------------------------------------------------ */
/* 计算属性                                                            */
/* ------------------------------------------------------------------ */

const headerTags = computed(() => [
  profileDraft.value.province || '未填省份',
  profileDraft.value.category || '未填科类',
  profileDraft.value.priority || '默认策略',
])

const profileSummary = computed(() => {
  const draft = profileDraft.value
  return [
    { label: '省份', value: draft.province || '未填写' },
    { label: '科类', value: draft.category || '未填写' },
    { label: '文化分', value: draft.culture_score || '未填写' },
    { label: '统考分', value: draft.province_score || '未填写' },
    { label: '全省位次', value: draft.rank || '未填写' },
    { label: '意向专业', value: draft.preferred_majors || '未填写' },
    { label: '意向城市', value: draft.preferred_cities || '未填写' },
    { label: '优先策略', value: draft.priority || '未填写' },
  ]
})

const backendOnline = computed(() => health.value?.status === 'ok')

const capabilities = [
  {
    title: '考生画像识别',
    desc: '从自然语言里自动抽取省份、科类、文化分、统考分、位次与意向专业，缺什么会主动追问。',
  },
  {
    title: '双源证据检索',
    desc: '联网检索最新招生信息 + 本地知识库（综合分折算、位次法等），结论带可点击引用来源。',
  },
  {
    title: '冲稳保梯度建议',
    desc: '按录取概率划分冲 / 稳 / 保三档，逐条给出参考分数位次、推荐理由与风险提示。',
  },
]

const heroMetrics = [
  { label: '执行链路', value: '画像 → 检索 → 推荐' },
  { label: '证据来源', value: '联网 + 知识库' },
  { label: '输出结果', value: '冲稳保三档建议' },
]

/* ------------------------------------------------------------------ */
/* 工具函数                                                            */
/* ------------------------------------------------------------------ */

function newId(prefix: string): string {
  messageSeq += 1
  return `${prefix}-${Date.now().toString(36)}-${messageSeq}`
}

function nowIso(): string {
  return new Date().toISOString()
}

async function scrollToBottom() {
  await nextTick()
  const el = messageListRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function persistSession() {
  saveSession({ userId: session.value.userId, threadId: session.value.threadId })
}

function pushPhase(node: string, message: string, index?: number, total?: number) {
  if (node) {
    visitedPhases.value.push(node)
    currentPhase.value = node
  }
  phaseMessage.value = message || ''
  if (typeof index === 'number') phaseIndex.value = index
  if (typeof total === 'number') phaseTotal.value = total
}

function resetTimeline() {
  visitedPhases.value = []
  currentPhase.value = ''
  phaseMessage.value = ''
  phaseIndex.value = 0
  phaseTotal.value = 0
  timelineVisible.value = false
}

function finishTimeline() {
  timelineVisible.value = false
  currentPhase.value = ''
  phaseMessage.value = ''
}

function mergeSources(
  current: SourceItem[] | undefined,
  incoming: SourceItem[] | undefined,
): SourceItem[] {
  const map = new Map<string, SourceItem>()
  for (const item of current ?? []) {
    if (item?.source_id) map.set(item.source_id, item)
  }
  for (const item of incoming ?? []) {
    if (item?.source_id) map.set(item.source_id, item)
  }
  return [...map.values()]
}

function buildFollowUps(source: {
  missing?: string[]
  questions?: string[]
  profile?: StudentProfile
}) {
  const chips: string[] = []
  for (const question of source.questions ?? []) {
    if (question && !chips.includes(question)) chips.push(question)
  }
  for (const field of source.missing ?? []) {
    const label = PROFILE_FIELD_LABELS[field] ?? field
    const text = `补充信息：我的${label}是 `
    if (!chips.includes(text)) chips.push(text)
  }
  const province = source.profile?.province ?? profileDraft.value.province
  const category = source.profile?.category ?? profileDraft.value.category
  const scope = `${province ?? ''}${category ?? ''}` || '本省'
  const fallbacks = [
    `${scope}的综合分是怎么折算的？文化课和专业课各占多少？`,
    '帮我把上面的推荐按录取概率从高到低重排一遍。',
    '这些院校的学费和招生计划人数大概是多少？',
    '如果文化课再提高 20 分，冲稳保梯度会怎么变？',
  ]
  for (const text of fallbacks) {
    if (chips.length >= 4) break
    if (!chips.includes(text)) chips.push(text)
  }
  followUps.value = chips.slice(0, 4)
}

/* ------------------------------------------------------------------ */
/* 数据加载                                                            */
/* ------------------------------------------------------------------ */

async function loadHealth() {
  healthError.value = ''
  try {
    health.value = await fetchHealth()
  } catch (error) {
    health.value = null
    healthError.value = error instanceof Error ? error.message : '健康检查失败'
  }
}

async function loadStarterPrompts() {
  try {
    const options = await fetchOptions()
    if (Array.isArray(options.starter_prompts) && options.starter_prompts.length > 0) {
      starterPrompts.value = options.starter_prompts
    }
  } catch {
    /* 保留内置起手问题 */
  }
}

async function loadHistory() {
  if (!session.value.threadId || !session.value.userId) return
  try {
    const history: ChatHistoryResponse = await fetchHistory(
      session.value.threadId,
      session.value.userId,
      50,
    )
    if (history.profile && Object.keys(history.profile).length > 0) {
      applyServerProfile(history.profile)
    }
    const restored: UiMessage[] = (history.messages ?? [])
      .filter((item) => item.role === 'user' || item.role === 'assistant')
      .map((item) => ({
        id: newId(item.role === 'user' ? 'u' : 'a'),
        role: item.role === 'user' ? 'user' : 'assistant',
        content: item.content ?? '',
        createdAt: item.created_at || nowIso(),
      }))
    if (restored.length > 0) {
      messages.value = restored
      await scrollToBottom()
    }
  } catch {
    /* 首次进入或后端未启动时静默失败 */
  }
}

/* ------------------------------------------------------------------ */
/* 交互动作                                                            */
/* ------------------------------------------------------------------ */

/** 把后端识别出的画像并入表单：只补空字段，用户的手动编辑永远优先 */
function applyServerProfile(incoming: StudentProfile | null | undefined) {
  if (!incoming || Object.keys(incoming).length === 0) return
  profileDraft.value = mergeProfileIntoDraft(profileDraft.value, incoming)
}

async function handleSaveProfile() {
  saveProfileDraft(profileDraft.value)
  await nextTick()
}

function handleNewChat() {
  if (streaming.value) return
  stopGeneration()
  messages.value = []
  errorMessage.value = ''
  composerText.value = ''
  followUps.value = []
  activeCite.value = ''
  resetTimeline()
  session.value = { ...session.value, threadId: `t-${Date.now().toString(36)}` }
  persistSession()
  void composerRef.value?.focus()
}

async function handleResetThread() {
  if (streaming.value) return
  stopGeneration()
  try {
    if (backendOnline.value && session.value.threadId && session.value.userId) {
      await resetThread(session.value.threadId, session.value.userId)
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '重置会话失败'
  }
  messages.value = []
  errorMessage.value = ''
  followUps.value = []
  activeCite.value = ''
  resetTimeline()
  session.value = { ...session.value, threadId: `t-${Date.now().toString(36)}` }
  persistSession()
}

function usePrompt(text: string) {
  composerText.value = text
  void composerRef.value?.focus()
}

function updateDraft(draft: ProfileDraft) {
  profileDraft.value = draft
}

/** 引用点击 → 定位并高亮对应来源卡片 */
function handleCiteClick(messageId: string, citeId: string) {
  activeCite.value = citeId
  sourceRefs.get(messageId)?.focusSource(citeId)
  if (citeTimer !== null) window.clearTimeout(citeTimer)
  citeTimer = window.setTimeout(() => {
    if (activeCite.value === citeId) activeCite.value = ''
  }, CITE_HIGHLIGHT_MS)
}

function bindSourceList(messageId: string, instance: unknown) {
  if (instance) sourceRefs.set(messageId, instance as InstanceType<typeof SourceList>)
  else sourceRefs.delete(messageId)
}

/* ------------------------------------------------------------------ */
/* 发送与 SSE 流式接收                                                  */
/* ------------------------------------------------------------------ */

function stopGeneration() {
  if (abortController) {
    abortController.abort()
    abortController = null
  }
  streaming.value = false
}

async function send() {
  const text = composerText.value.trim()
  if (!text || streaming.value) return

  errorMessage.value = ''
  followUps.value = []
  activeCite.value = ''
  resetTimeline()
  composerText.value = ''

  messages.value.push({
    id: newId('u'),
    role: 'user',
    content: text,
    createdAt: nowIso(),
  })

  const assistantId = newId('a')
  messages.value.push({
    id: assistantId,
    role: 'assistant',
    content: '',
    createdAt: nowIso(),
  })

  streaming.value = true
  timelineVisible.value = true
  const controller = new AbortController()
  abortController = controller
  await scrollToBottom()

  const payload = {
    query: text,
    user_id: session.value.userId,
    thread_id: session.value.threadId,
    tenant_id: TENANT_ID,
    profile: draftToProfile(profileDraft.value),
    max_iterations: MAX_ITERATIONS,
  }

  let finalAnswer = ''
  let finalSources: SourceItem[] = []
  let finalRecommendations: Recommendations | undefined
  let finalSummary = ''

  const updateAssistant = (patch: Partial<UiMessage>) => {
    const index = messages.value.findIndex((item) => item.id === assistantId)
    const current = messages.value[index]
    if (!current) return
    messages.value[index] = { ...current, ...patch }
  }

  try {
    await streamChat(
      payload,
      {
        onStatus: (event) => {
          phaseMessage.value = event.message || phaseMessage.value
          timelineVisible.value = true
        },
        onPhase: (event) => {
          pushPhase(event.node, event.message, event.index, event.total)
          timelineVisible.value = true
          void scrollToBottom()
        },
        onProfile: (event) => {
          applyServerProfile(event.profile)
          buildFollowUps({
            missing: event.missing,
            questions: event.questions,
            profile: event.profile ?? draftToProfile(profileDraft.value),
          })
        },
        onSources: (event) => {
          finalSources = mergeSources(finalSources, event.sources)
          updateAssistant({ sources: [...finalSources] })
          void scrollToBottom()
        },
        onRecommendation: (event) => {
          finalRecommendations = event.recommendations
          finalSummary = event.summary || finalSummary
          updateAssistant({ recommendations: event.recommendations, summary: event.summary })
          void scrollToBottom()
        },
        onFinal: (event) => {
          finalAnswer = event.answer || ''
          finalSources = mergeSources(finalSources, event.sources)
          if (event.recommendations) finalRecommendations = event.recommendations
          applyServerProfile(event.profile)
          updateAssistant({
            content: finalAnswer || '已完成，但后端未返回正文。',
            sources: [...finalSources],
            recommendations: finalRecommendations,
            summary: finalSummary,
            stats: event.stats,
            route: event.route,
          })
          finishTimeline()
          void scrollToBottom()
        },
        onError: (event) => {
          throw new ApiError(event.message || '服务端执行异常')
        },
      },
      controller.signal,
    )
  } catch (error) {
    const aborted =
      controller.signal.aborted ||
      (error as { name?: string } | null)?.name === 'AbortError' ||
      (error instanceof DOMException && error.name === 'AbortError')
    if (aborted) {
      updateAssistant({
        content: finalAnswer || '已停止生成，你可以修改问题后重新发送。',
        sources: finalSources,
        recommendations: finalRecommendations,
        summary: finalSummary,
      })
    } else {
      const message = error instanceof Error ? error.message : '请求失败'
      errorMessage.value = message
      updateAssistant({
        content: finalAnswer || `请求失败：${message}`,
        sources: finalSources,
        recommendations: finalRecommendations,
        error: !finalAnswer,
      })
    }
  } finally {
    if (abortController === controller) abortController = null
    streaming.value = false
    finishTimeline()
    if (followUps.value.length === 0) {
      buildFollowUps({ profile: draftToProfile(profileDraft.value) })
    }
    await scrollToBottom()
  }
}

/* ------------------------------------------------------------------ */
/* 生命周期与持久化                                                    */
/* ------------------------------------------------------------------ */

watch(
  profileDraft,
  (value) => {
    saveProfileDraft(value)
  },
  { deep: true },
)

watch(session, persistSession, { deep: true })

onMounted(async () => {
  saveProfileDraft(profileDraft.value)
  await loadHealth()
  await Promise.all([loadStarterPrompts(), loadHistory()])
})

onBeforeUnmount(() => {
  stopGeneration()
  if (citeTimer !== null) window.clearTimeout(citeTimer)
})
</script>

<template>
  <div class="app-shell">
    <div v-if="sidebarOpen" class="drawer-mask" aria-hidden="true" @click="sidebarOpen = false"></div>

    <ChatSidebar
      :draft="profileDraft"
      :session="session"
      :prompts="starterPrompts"
      :streaming="streaming"
      :open="sidebarOpen"
      @update:draft="updateDraft"
      @save-profile="handleSaveProfile"
      @new-chat="handleNewChat"
      @reset-thread="handleResetThread"
      @use-prompt="usePrompt"
      @close="sidebarOpen = false"
    />

    <main class="chat-main">
      <header class="main-header">
        <div>
          <h2>艺术生志愿填报助手</h2>
          <p>说出你的分数、科类与意向，系统自动完成画像识别、双源检索与冲稳保梯度建议。</p>
        </div>
        <div class="header-side">
          <div class="header-tags">
            <span>{{ backendOnline ? '后端已连接' : '后端未连接' }}</span>
            <span v-for="tag in headerTags" :key="tag">{{ tag }}</span>
          </div>
          <RouterLink class="ghost-btn" to="/admin/knowledge">管理端</RouterLink>
          <button
            class="ghost-btn menu-btn"
            type="button"
            aria-label="展开或收起侧栏"
            @click="sidebarOpen = !sidebarOpen"
          >
            侧栏
          </button>
        </div>
      </header>

      <div ref="messageListRef" class="message-list">
        <!-- 首屏引导面板 -->
        <section v-if="messages.length === 0" class="onboarding-panel" aria-label="使用引导">
          <div class="hero-panel">
            <p class="hero-badge">画像识别 · 双源检索 · 冲稳保</p>
            <h3>先说分数和意向，剩下的交给艺术生志愿填报助手</h3>
            <p class="hero-desc">
              例如：“我是河南美术生，统考235分、文化课480分，想学视觉传达设计，帮我推荐院校”。
              系统会先确认你的考生画像，再联网与查库取证，最后给出带来源的志愿建议。
            </p>
            <div class="metric-grid">
              <article v-for="item in heroMetrics" :key="item.label">
                <p>{{ item.label }}</p>
                <strong>{{ item.value }}</strong>
              </article>
            </div>
          </div>

          <div class="capability-grid">
            <article v-for="item in capabilities" :key="item.title" class="capability-card">
              <h4>{{ item.title }}</h4>
              <p>{{ item.desc }}</p>
            </article>
          </div>

          <div class="guide-panel">
            <h4>当前考生画像</h4>
            <p class="section-sub">画像会随每次提问自动发送给后端，可在左侧修改并保存到本机。</p>
            <div class="profile-summary">
              <div v-for="item in profileSummary" :key="item.label" class="profile-summary-item">
                <span>{{ item.label }}</span>
                <strong>{{ item.value }}</strong>
              </div>
            </div>
          </div>

          <div class="guide-panel">
            <h4>示例问题</h4>
            <div class="prompt-list">
              <button
                v-for="(prompt, index) in starterPrompts.slice(0, 4)"
                :key="`seed-${index}`"
                class="prompt-chip"
                type="button"
                :aria-label="`使用示例问题：${prompt}`"
                @click="usePrompt(prompt)"
              >
                {{ prompt }}
              </button>
            </div>
          </div>

          <p v-if="healthError" class="hint-text">
            后端连接检查失败：{{ healthError }}（请确认后端已在 127.0.0.1:8000 启动）
          </p>
        </section>

        <MessageBubble
          v-for="message in messages"
          :key="message.id"
          :message="message"
          :active-cite="activeCite"
          :bind-source-list="(instance: unknown) => bindSourceList(message.id, instance)"
          @cite-click="(citeId: string) => handleCiteClick(message.id, citeId)"
        />

        <PhaseTimeline
          v-if="timelineVisible"
          :visited="visitedPhases"
          :current="currentPhase"
          :message="phaseMessage"
          :finished="!streaming"
          :index="phaseIndex"
          :total="phaseTotal"
        />

        <FollowUpChips
          v-if="!streaming && messages.length > 0 && followUps.length > 0"
          :chips="followUps"
          @pick="usePrompt"
        />
      </div>

      <p v-if="errorMessage" class="error-banner" role="alert">{{ errorMessage }}</p>

      <Composer
        ref="composerRef"
        v-model="composerText"
        :streaming="streaming"
        :can-send="true"
        @submit="send"
        @stop="stopGeneration"
      />
    </main>
  </div>
</template>
