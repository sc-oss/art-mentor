<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'

import { ApiError, fetchHealth, fetchHistory, fetchOptions, resetThread, streamChat } from '@/api/client'
import ChatSidebar from '@/components/ChatSidebar.vue'
import Composer from '@/components/Composer.vue'
import ExtensionQuestions from '@/components/ExtensionQuestions.vue'
import FollowUpChips from '@/components/FollowUpChips.vue'
import MessageBubble from '@/components/MessageBubble.vue'
import PhaseTimeline from '@/components/PhaseTimeline.vue'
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

const session = ref<SessionDraft>(loadSession())
const profileDraft = ref<ProfileDraft>(loadProfileDraft())

const messages = ref<UiMessage[]>([])
const composerText = ref('')
const streaming = ref(false)
const errorMessage = ref('')
const health = ref<HealthResponse | null>(null)
const healthError = ref('')
const sidebarOpen = ref(false)

const starterPrompts = ref<string[]>([...FALLBACK_OPTIONS.starter_prompts])

const visitedPhases = ref<string[]>([])
const currentPhase = ref('')
const phaseMessage = ref('')
const timelineVisible = ref(false)
const phaseIndex = ref(0)
const phaseTotal = ref(0)

const followUps = ref<string[]>([])
/** 本轮答复模式：recommend / consult / followup / clarify / chitchat */
const responseMode = ref('consult')

let abortController: AbortController | null = null
let messageSeq = 0

const messageListRef = ref<HTMLElement | null>(null)
const composerRef = ref<InstanceType<typeof Composer> | null>(null)

/* ------------------------------------------------------------------ */
/* 计算属性                                                            */
/* ------------------------------------------------------------------ */

const backendOnline = computed(() => health.value?.status === 'ok')

/** 空会话时的问候语：有画像时带上省份/科类 */
const welcomeGreeting = computed(() => {
  const province = profileDraft.value.province
  const category = profileDraft.value.category
  return province && category
    ? `你好，${province}的${category}考生，我是鲸导师`
    : '你好，我是鲸导师，有什么可以帮你的？'
})

/** 扩展性问题：基于最后一条带推荐卡片的回答生成，历史会话也能显示 */
const extensionQuestions = computed(() => {
  const lastAssistant = [...messages.value].reverse().find((item) => item.role === 'assistant')
  const recs = lastAssistant?.recommendations
  if (!lastAssistant || !recs) return []
  const buckets = ['chong', 'wen', 'bao'] as const
  const hasAny = buckets.some((key) => {
    const items = recs[key]
    return Array.isArray(items) && items.length > 0
  })
  if (!hasAny) return []

  const pool: string[] = []
  for (const key of buckets) {
    const items = recs[key]
    if (Array.isArray(items) && items.length > 0) {
      const first = items[0]
      const college = first && typeof first.college === 'string' ? first.college : ''
      if (college) {
        pool.push(`帮我分析一下「${college}」这个专业组的录取机会和风险`)
        break
      }
    }
  }
  pool.push('这些院校的学费和招生计划人数大概是多少？')
  pool.push('如果文化课再提高 20 分，冲稳保梯度会怎么变？')
  pool.push('帮我对比一下这些院校的录取难度和所在城市')
  pool.push('这些院校里哪些是公办、哪些是民办？')
  pool.push('这个分数段还有哪些保底院校可以补充？')
  const province = profileDraft.value.province
  const category = profileDraft.value.category
  if (province && category) {
    pool.push(`${province}${category}还有哪些批次和院校可以报？`)
  }
  const existing = new Set(followUps.value)
  return pool.filter((question) => !existing.has(question)).slice(0, 3)
})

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
  if (responseMode.value === 'chitchat') {
    // 日常聊天 / 情绪倾诉：不追加政策或推荐类追问
    followUps.value = chips.slice(0, 3)
    return
  }
  if (responseMode.value !== 'recommend') {
    // 政策/折算咨询：不要出现「重排推荐」「这些院校学费」之类无卡片的追问
    const consultFallbacks = [
      `${scope}本科批的文化/专业控制线是多少？`,
      `${scope}平行志愿的投档规则是什么？`,
      '征集志愿是什么时候，怎么填？',
      '文化课和专业课成绩怎么一起算？',
    ]
    for (const text of consultFallbacks) {
      if (chips.length >= 3) break
      if (!chips.includes(text)) chips.push(text)
    }
    followUps.value = chips.slice(0, 3)
    return
  }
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
        ...(item.role === 'assistant' &&
        item.recommendations &&
        Object.keys(item.recommendations).length > 0
          ? { recommendations: item.recommendations }
          : {}),
        ...(item.summary ? { summary: item.summary } : {}),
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
  resetTimeline()
  session.value = { ...session.value, threadId: `t-${Date.now().toString(36)}` }
  persistSession()
  sidebarOpen.value = false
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
  resetTimeline()
  session.value = { ...session.value, threadId: `t-${Date.now().toString(36)}` }
  persistSession()
  sidebarOpen.value = false
}

function usePrompt(text: string) {
  composerText.value = text
  void composerRef.value?.focus()
}

function updateDraft(draft: ProfileDraft) {
  profileDraft.value = draft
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
  responseMode.value = 'consult'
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
        onRoute: (event) => {
          responseMode.value = event.response_mode || 'consult'
        },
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
        onAnswerDelta: (event) => {
          if (!event.delta) return
          finalAnswer += event.delta
          updateAssistant({ content: finalAnswer })
          void scrollToBottom()
        },
        onFinal: (event) => {
          finalAnswer = event.answer || ''
          finalSources = mergeSources(finalSources, event.sources)
          if (event.recommendations) finalRecommendations = event.recommendations
          applyServerProfile(event.profile)
          if (event.response_mode === 'clarify' && event.follow_up_questions?.length) {
            followUps.value = event.follow_up_questions.slice(0, 3)
          }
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
})
</script>

<template>
  <div class="chat-page">
    <div
      v-if="sidebarOpen"
      class="chat-mask"
      aria-hidden="true"
      @click="sidebarOpen = false"
    ></div>

    <ChatSidebar
      :draft="profileDraft"
      :streaming="streaming"
      :open="sidebarOpen"
      @update:draft="updateDraft"
      @save-profile="handleSaveProfile"
      @new-chat="handleNewChat"
      @reset-thread="handleResetThread"
      @close="sidebarOpen = false"
    />

    <main class="chat-main-panel">
      <header class="chat-topbar">
        <button
          class="chat-menu-btn"
          type="button"
          aria-label="打开侧栏"
          @click="sidebarOpen = true"
        >
          <span></span><span></span><span></span>
        </button>
        <div class="chat-topbar-title">
          <span class="chat-topbar-logo">鲸</span>
          <span>鲸导师</span>
        </div>
        <div class="chat-topbar-right">
          <span class="chat-status" :class="{ online: backendOnline }">
            <i></i>{{ backendOnline ? '已连接' : '未连接' }}
          </span>
          <RouterLink class="chat-admin-link" to="/admin/knowledge">管理端</RouterLink>
        </div>
      </header>

      <div ref="messageListRef" class="chat-scroll">
        <div class="chat-column">
          <!-- 空会话欢迎区 -->
          <section v-if="messages.length === 0" class="chat-welcome" aria-label="开始对话">
            <div class="chat-welcome-mark" aria-hidden="true">鲸</div>
            <h1>{{ welcomeGreeting }}</h1>
            <p class="chat-welcome-sub">
              分数是风向，兴趣是罗盘。先聊聊你想去的城市和喜欢的专业，鲸导师陪你把这盘志愿棋一步步下稳。
            </p>
            <div class="chat-suggestions">
              <button
                v-for="(prompt, index) in starterPrompts.slice(0, 4)"
                :key="`seed-${index}`"
                class="chat-suggestion"
                type="button"
                :aria-label="`使用示例问题：${prompt}`"
                @click="usePrompt(prompt)"
              >
                <span class="chat-suggestion-icon" aria-hidden="true">↗</span>
                <span>{{ prompt }}</span>
              </button>
            </div>
            <p v-if="healthError" class="chat-inline-error">
              后端连接检查失败：{{ healthError }}（请确认后端已启动）
            </p>
          </section>

          <template v-else>
            <MessageBubble
              v-for="message in messages"
              :key="message.id"
              :message="message"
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

            <ExtensionQuestions
              v-if="!streaming && extensionQuestions.length > 0"
              :questions="extensionQuestions"
              @pick="usePrompt"
            />
          </template>
        </div>
      </div>

      <div class="chat-composer-wrap">
        <div class="chat-column">
          <p v-if="errorMessage" class="chat-error" role="alert">{{ errorMessage }}</p>
          <Composer
            ref="composerRef"
            v-model="composerText"
            :streaming="streaming"
            :can-send="true"
            @submit="send"
            @stop="stopGeneration"
          />
        </div>
      </div>
    </main>
  </div>
</template>

<style scoped>
/* ------------------------------------------------------------------ */
/* 用户端：聊天优先布局（桌面 / 移动端双端）                             */
/* ------------------------------------------------------------------ */
.chat-page {
  position: fixed;
  inset: 0;
  height: 100dvh;
  display: flex;
  overflow: hidden;
  color: var(--text);
}

/* 移动端抽屉遮罩（桌面隐藏） */
.chat-mask {
  display: none;
}

.chat-main-panel {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--surface);
}

.chat-topbar {
  flex: 0 0 auto;
  height: 56px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 18px;
  border-bottom: 1px solid var(--border);
  background: var(--surface);
}

.chat-menu-btn {
  display: none;
  width: 36px;
  height: 36px;
  padding: 9px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--surface);
  cursor: pointer;
  flex-direction: column;
  justify-content: space-between;
}

.chat-menu-btn span {
  display: block;
  height: 1.5px;
  border-radius: 2px;
  background: var(--text-soft);
}

.chat-topbar-title {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  font-size: 15px;
  font-weight: 650;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.chat-topbar-logo {
  width: 26px;
  height: 26px;
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 8px;
  background: linear-gradient(135deg, var(--indigo-600), #6a4bd0);
  color: #fff;
  font-size: 13px;
  font-weight: 800;
}

.chat-topbar-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 12px;
  flex: none;
}

.chat-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
  white-space: nowrap;
}

.chat-status i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--tone-danger);
}

.chat-status.online i {
  background: var(--tone-bao);
}

.chat-admin-link {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-soft);
  text-decoration: none;
  padding: 5px 10px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface);
  transition: var(--transition);
  white-space: nowrap;
}

.chat-admin-link:hover {
  color: var(--indigo-700);
  border-color: var(--border-strong);
}

.chat-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
  padding: 22px 18px 10px;
  scrollbar-width: thin;
  scrollbar-gutter: stable;
}

.chat-column {
  width: 100%;
  max-width: 1160px;
  margin: 0 auto;
}

/* 空会话：居中欢迎 + 示例问题 */
.chat-welcome {
  min-height: min(62vh, 540px);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 24px 0 36px;
}

.chat-welcome-mark {
  width: 46px;
  height: 46px;
  border-radius: 14px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, var(--indigo-600), #6a4bd0);
  color: #fff;
  font-size: 20px;
  font-weight: 800;
  box-shadow: var(--shadow-brand);
}

.chat-welcome h1 {
  margin: 18px 0 0;
  font-size: clamp(24px, 3.2vw, 32px);
  font-weight: 700;
  letter-spacing: -0.02em;
}

.chat-welcome-sub {
  margin: 10px 0 0;
  max-width: 560px;
  font-size: 14px;
  line-height: 1.75;
  color: var(--text-soft);
}

.chat-suggestions {
  margin-top: 26px;
  width: 100%;
  max-width: 660px;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.chat-suggestion {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 14px;
  background: var(--surface-2);
  color: var(--text-soft);
  font: inherit;
  font-size: 13px;
  line-height: 1.55;
  text-align: left;
  cursor: pointer;
  transition: var(--transition);
}

.chat-suggestion:hover {
  border-color: var(--border-strong);
  background: var(--indigo-100);
  color: var(--text);
  transform: translateY(-1px);
}

.chat-suggestion-icon {
  flex: 0 0 auto;
  color: var(--indigo-600);
  font-weight: 700;
}

.chat-inline-error {
  margin: 18px 0 0;
  font-size: 12px;
  color: var(--tone-danger);
}

/* 输入区 */
.chat-composer-wrap {
  flex: 0 0 auto;
  padding: 8px 18px calc(10px + env(safe-area-inset-bottom));
  background: var(--surface);
}

/* 输入区保持较窄的阅读宽度；推荐卡片所在的消息列更宽以横铺三档 */
.chat-composer-wrap .chat-column {
  max-width: 880px;
}

.chat-error {
  margin: 0 0 8px;
  padding: 9px 12px;
  border: 1px solid var(--tone-danger);
  border-radius: 12px;
  background: rgba(217, 63, 92, 0.08);
  color: var(--tone-danger);
  font-size: 12.5px;
}

@media (max-width: 900px) {
  .chat-mask {
    display: block;
    position: fixed;
    inset: 0;
    z-index: 35;
    background: rgba(16, 19, 42, 0.42);
    backdrop-filter: blur(1px);
  }

  .chat-menu-btn {
    display: flex;
  }

  .chat-topbar {
    height: auto;
    min-height: 56px;
    padding: 0 12px;
    padding-top: env(safe-area-inset-top);
  }

  .chat-scroll {
    padding: 16px 12px 6px;
  }

  .chat-composer-wrap {
    padding: 6px 12px calc(8px + env(safe-area-inset-bottom));
  }

  .chat-welcome {
    min-height: min(58vh, 460px);
    padding: 18px 0 26px;
  }

  .chat-suggestions {
    margin-top: 20px;
    grid-template-columns: 1fr;
  }
}

@media (max-width: 480px) {
  .chat-topbar-title {
    font-size: 14px;
  }

  .chat-status {
    font-size: 11px;
  }

  .chat-admin-link {
    padding: 4px 8px;
  }
}
</style>
