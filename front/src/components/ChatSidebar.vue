<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { fetchKnowledgeStats, fetchOptions, searchKnowledge } from '@/api/client'
import { FALLBACK_OPTIONS } from '@/types'
import type { KnowledgeSearchResult, KnowledgeStats, MetaOptions } from '@/types'
import type { ProfileDraft, SessionDraft } from '@/utils/storage'

const props = defineProps<{
  draft: ProfileDraft
  session: SessionDraft
  prompts: string[]
  streaming: boolean
  /** 移动端抽屉是否展开 */
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'update:draft', draft: ProfileDraft): void
  (e: 'save-profile'): void
  (e: 'new-chat'): void
  (e: 'reset-thread'): void
  (e: 'use-prompt', prompt: string): void
  (e: 'close'): void
}>()

const options = ref<MetaOptions>({ ...FALLBACK_OPTIONS })
const optionsFallback = ref(false)
const stats = ref<KnowledgeStats | null>(null)
const statsError = ref('')
const savedFlag = ref(false)

const kbQuery = ref('')
const kbLoading = ref(false)
const kbError = ref('')
const kbResults = ref<KnowledgeSearchResult[]>([])

let statsController: AbortController | null = null
let searchController: AbortController | null = null
let savedTimer: number | null = null

const field =
  <K extends keyof ProfileDraft>(key: K) =>
  (event: Event) => {
    const target = event.target as HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement
    emit('update:draft', { ...props.draft, [key]: target.value })
  }

const newThreadLabel = computed(() => props.session.threadId || '（未设置）')

/** 画像填写完成度（用于概览提示） */
const filledCount = computed(() => {
  const draft = props.draft
  const values = [
    draft.province,
    draft.category,
    draft.culture_score,
    draft.province_score,
    draft.rank,
    draft.preferred_majors,
    draft.preferred_cities,
    draft.priority,
  ]
  return values.filter((value) => value.trim()).length
})

async function loadMeta() {
  try {
    const remote = await fetchOptions()
    options.value = {
      provinces: remote.provinces?.length ? remote.provinces : FALLBACK_OPTIONS.provinces,
      exam_categories: remote.exam_categories?.length
        ? remote.exam_categories
        : FALLBACK_OPTIONS.exam_categories,
      stages: remote.stages?.length ? remote.stages : FALLBACK_OPTIONS.stages,
      priorities: remote.priorities?.length ? remote.priorities : FALLBACK_OPTIONS.priorities,
      starter_prompts: remote.starter_prompts?.length
        ? remote.starter_prompts
        : FALLBACK_OPTIONS.starter_prompts,
    }
    optionsFallback.value = false
  } catch {
    options.value = { ...FALLBACK_OPTIONS }
    optionsFallback.value = true
  }
}

async function loadKnowledgeStats() {
  statsController?.abort()
  statsController = new AbortController()
  statsError.value = ''
  try {
    stats.value = await fetchKnowledgeStats(statsController.signal)
  } catch (error) {
    if ((error as { name?: string })?.name === 'AbortError') return
    statsError.value = error instanceof Error ? error.message : '知识库状态获取失败'
  }
}

async function runKnowledgeSearch() {
  const query = kbQuery.value.trim()
  if (!query || kbLoading.value) return
  kbLoading.value = true
  kbError.value = ''
  searchController?.abort()
  searchController = new AbortController()
  try {
    const response = await searchKnowledge(query, 5, searchController.signal)
    kbResults.value = response.results ?? []
  } catch (error) {
    if ((error as { name?: string })?.name === 'AbortError') return
    kbError.value = error instanceof Error ? error.message : '知识库检索失败'
    kbResults.value = []
  } finally {
    kbLoading.value = false
  }
}

function handleSave() {
  emit('save-profile')
  savedFlag.value = true
  if (savedTimer !== null) window.clearTimeout(savedTimer)
  savedTimer = window.setTimeout(() => {
    savedFlag.value = false
  }, 2200)
}

onMounted(() => {
  void loadMeta()
  void loadKnowledgeStats()
})

onBeforeUnmount(() => {
  statsController?.abort()
  searchController?.abort()
  if (savedTimer !== null) window.clearTimeout(savedTimer)
})
</script>

<template>
  <aside
    class="chat-sidebar"
    :class="{ open }"
    aria-label="会话与考生画像侧栏"
  >
    <div class="sidebar-brand">
      <p class="brand-badge">Art Mentor</p>
      <h1>艺术生志愿填报助手</h1>
      <p class="brand-desc">画像识别 · 双源检索 · 冲稳保梯度建议</p>
      <div class="brand-actions">
        <button
          class="new-chat-btn"
          type="button"
          aria-label="新建会话"
          :disabled="streaming"
          @click="emit('new-chat')"
        >
          新建会话
        </button>
        <button
          class="ghost-btn"
          type="button"
          aria-label="重置当前会话记忆"
          :disabled="streaming"
          @click="emit('reset-thread')"
        >
          清空记忆
        </button>
      </div>
    </div>

    <div class="sidebar-scroll">
      <!-- 考生画像 -->
      <section class="sidebar-section" aria-labelledby="profile-title">
        <div class="section-head">
          <h2 id="profile-title" class="section-title">考生画像</h2>
          <span v-if="savedFlag" class="saved-flag" role="status">已保存</span>
          <span v-else class="section-sub">{{ filledCount }}/8 已填写</span>
        </div>

        <div class="form-row">
          <div class="field">
            <label for="pf-province">省份</label>
            <select
              id="pf-province"
              class="sidebar-select"
              :value="draft.province"
              aria-label="考生所在省份"
              @change="field('province')($event)"
            >
              <option value="">请选择</option>
              <option v-for="item in options.provinces" :key="item" :value="item">{{ item }}</option>
            </select>
          </div>
          <div class="field">
            <label for="pf-category">科类</label>
            <select
              id="pf-category"
              class="sidebar-select"
              :value="draft.category"
              aria-label="考生科类"
              @change="field('category')($event)"
            >
              <option value="">请选择</option>
              <option v-for="item in options.exam_categories" :key="item" :value="item">
                {{ item }}
              </option>
            </select>
          </div>
        </div>

        <div class="form-row">
          <div class="field">
            <label for="pf-culture">文化分</label>
            <input
              id="pf-culture"
              class="sidebar-input"
              type="number"
              inputmode="numeric"
              min="0"
              max="750"
              placeholder="如 480"
              :value="draft.culture_score"
              aria-label="文化课分数"
              @input="field('culture_score')($event)"
            />
          </div>
          <div class="field">
            <label for="pf-province-score">统考分</label>
            <input
              id="pf-province-score"
              class="sidebar-input"
              type="number"
              inputmode="numeric"
              min="0"
              placeholder="如 235"
              :value="draft.province_score"
              aria-label="省统考分数"
              @input="field('province_score')($event)"
            />
          </div>
        </div>

        <div class="field">
          <label for="pf-rank">全省位次</label>
          <input
            id="pf-rank"
            class="sidebar-input"
            type="number"
            inputmode="numeric"
            min="1"
            placeholder="如 12000（位次越准，梯度越稳）"
            :value="draft.rank"
            aria-label="全省位次"
            @input="field('rank')($event)"
          />
        </div>

        <div class="field">
          <label for="pf-majors">意向专业</label>
          <input
            id="pf-majors"
            class="sidebar-input"
            type="text"
            placeholder="多个用、分隔，如 视觉传达设计、环境设计"
            :value="draft.preferred_majors"
            aria-label="意向专业"
            @input="field('preferred_majors')($event)"
          />
        </div>

        <div class="field">
          <label for="pf-cities">意向城市</label>
          <input
            id="pf-cities"
            class="sidebar-input"
            type="text"
            placeholder="多个用、分隔，如 杭州、成都"
            :value="draft.preferred_cities"
            aria-label="意向城市"
            @input="field('preferred_cities')($event)"
          />
        </div>

        <div class="field">
          <label for="pf-priority">优先策略</label>
          <select
            id="pf-priority"
            class="sidebar-select"
            :value="draft.priority"
            aria-label="志愿填报优先策略"
            @change="field('priority')($event)"
          >
            <option value="">请选择</option>
            <option v-for="item in options.priorities" :key="item" :value="item">{{ item }}</option>
          </select>
        </div>

        <button
          class="new-chat-btn"
          type="button"
          aria-label="保存考生画像到本地"
          @click="handleSave"
        >
          保存画像
        </button>
        <p class="hint-text">
          画像会保存在本机浏览器（localStorage），每次提问自动随请求发送给后端。
          <template v-if="optionsFallback">（未连上后端，选项使用内置默认值）</template>
        </p>
      </section>

      <!-- 知识库状态 -->
      <section class="sidebar-section" aria-labelledby="kb-title">
        <div class="section-head">
          <h2 id="kb-title" class="section-title">知识库状态</h2>
          <button
            class="ghost-btn"
            type="button"
            aria-label="刷新知识库状态"
            @click="loadKnowledgeStats"
          >
            刷新
          </button>
        </div>

        <div v-if="stats" class="status-list">
          <div class="status-item">
            <span><i class="dot" :class="stats.available ? 'ok' : 'warn'"></i>可用性</span>
            <span class="status-value">{{ stats.available ? '可用' : '不可用' }}</span>
          </div>
          <div class="status-item">
            <span>检索后端</span>
            <span class="status-value">{{ stats.backend || '—' }}</span>
          </div>
          <div class="status-item">
            <span>文档 / 切片</span>
            <span class="status-value">{{ stats.documents }} / {{ stats.chunks }}</span>
          </div>
          <div class="status-item">
            <span>向量模型</span>
            <span class="status-value">{{ stats.embedding_model }} · {{ stats.dim }}维</span>
          </div>
          <div class="status-item">
            <span>集合名</span>
            <span class="status-value">{{ stats.collection }}</span>
          </div>
        </div>
        <p v-else-if="statsError" class="hint-text">知识库状态获取失败：{{ statsError }}</p>
        <p v-else class="hint-text">正在读取知识库状态…</p>

        <div class="kb-search">
          <input
            v-model="kbQuery"
            class="sidebar-input"
            type="search"
            placeholder="试搜知识库，如：综合分"
            aria-label="知识库检索关键词"
            @keydown.enter.prevent="runKnowledgeSearch"
          />
          <button
            class="ghost-btn"
            type="button"
            aria-label="检索知识库"
            :disabled="kbLoading || !kbQuery.trim()"
            @click="runKnowledgeSearch"
          >
            {{ kbLoading ? '检索中' : '检索' }}
          </button>
        </div>
        <p v-if="kbError" class="hint-text">{{ kbError }}</p>
        <div v-for="item in kbResults" :key="item.source_id" class="kb-result">
          <strong>{{ item.title }}</strong>
          <span class="kb-score">相似度 {{ item.score.toFixed(2) }} · {{ item.source_id }}</span>
          <span>{{ item.snippet }}</span>
        </div>
      </section>

      <!-- 起手问题 -->
      <section class="sidebar-section" aria-labelledby="prompt-title">
        <div class="section-head">
          <h2 id="prompt-title" class="section-title">起手问题</h2>
          <span class="section-sub">{{ prompts.length }} 条</span>
        </div>
        <div class="quick-entry">
          <div v-for="(item, index) in prompts" :key="`${index}-${item}`" class="quick-entry-row">
            <button
              class="quick-entry-btn"
              type="button"
              :aria-label="`使用起手问题：${item}`"
              :title="item"
              @click="emit('use-prompt', item)"
            >
              {{ index + 1 }}. {{ item }}
            </button>
          </div>
        </div>
        <p class="hint-text">
          也可以直接粘贴语音转写文本，系统会自动提取省份、分数与意向专业。
        </p>
      </section>

      <section class="sidebar-section" aria-labelledby="session-title">
        <div class="section-head">
          <h2 id="session-title" class="section-title">会话记忆键</h2>
        </div>
        <div class="status-item">
          <span>用户</span>
          <span class="status-value">{{ session.userId }}</span>
        </div>
        <div class="status-item">
          <span>会话</span>
          <span class="status-value">{{ newThreadLabel }}</span>
        </div>
        <button
          class="ghost-btn header-ghost-btn"
          type="button"
          aria-label="从后端读取历史会话"
          :disabled="streaming"
          @click="emit('reset-thread')"
        >
          读取 / 重置后端记忆
        </button>
      </section>
    </div>

    <button
      class="ghost-btn drawer-close"
      type="button"
      aria-label="收起侧栏"
      @click="emit('close')"
    >
      收起侧栏
    </button>
  </aside>
</template>

<style scoped>
.quick-entry-row {
  display: block;
}

.drawer-close {
  display: none;
}

@media (max-width: 1024px) {
  .drawer-close {
    display: block;
    width: 100%;
  }
}
</style>
