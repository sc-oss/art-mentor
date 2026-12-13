<script setup lang="ts">
import { computed } from 'vue'

import RecommendationPanel from '@/components/RecommendationPanel.vue'
import SourceList from '@/components/SourceList.vue'
import type { Recommendations, SourceItem, UiMessage } from '@/types'
import { markdownToHtml } from '@/utils/markdown'

const props = defineProps<{
  message: UiMessage
  /** 当前高亮的引用 ID（由父组件联动来源列表） */
  activeCite?: string
  /** 把 SourceList 实例（含 focusSource 方法）回传给父组件，用于引用点击联动 */
  bindSourceList?: (instance: unknown) => void
}>()

const emit = defineEmits<{
  (e: 'cite-click', citeId: string): void
}>()

const isUser = computed(() => props.message.role === 'user')

const sources = computed<SourceItem[]>(() => props.message.sources ?? [])

const recommendations = computed<Recommendations | undefined>(() => props.message.recommendations)

const html = computed(() =>
  markdownToHtml(props.message.content ?? '', { citations: props.message.role !== 'user' }),
)

function handleClick(event: MouseEvent) {
  const target = (event.target as HTMLElement | null)?.closest?.('.cite') as HTMLElement | null
  if (!target) return
  const citeId = target.dataset.cite
  if (!citeId) return
  event.preventDefault()
  emit('cite-click', citeId)
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  const target = (event.target as HTMLElement | null)?.closest?.('.cite') as HTMLElement | null
  if (!target) return
  const citeId = target.dataset.cite
  if (!citeId) return
  event.preventDefault()
  emit('cite-click', citeId)
}

/** SourceList 实例挂载/卸载时回传父组件 */
function setSourceRef(instance: unknown) {
  props.bindSourceList?.(instance ?? null)
}
</script>

<template>
  <article class="message-row" :class="isUser ? 'role-user' : 'role-assistant'">
    <div class="avatar" aria-hidden="true">{{ isUser ? '你' : 'AI' }}</div>
    <div class="message-body">
      <div
        class="bubble markdown-body"
        :class="{ 'is-error': message.error }"
        v-html="html"
        @click="handleClick"
        @keydown="handleKeydown"
      ></div>

      <RecommendationPanel
        v-if="!isUser && recommendations"
        :recommendations="recommendations"
        :summary="message.summary"
      />

      <SourceList
        v-if="!isUser && sources.length > 0"
        :ref="setSourceRef"
        :sources="sources"
        :active-cite="activeCite"
      />

      <div v-if="!isUser && message.stats" class="message-meta">
        <span v-if="message.route">链路：{{ message.route === 'volunteer' ? '志愿填报' : '自由对话' }}</span>
        <span v-if="typeof message.stats.web_hits === 'number'">联网命中 {{ message.stats.web_hits }}</span>
        <span v-if="typeof message.stats.local_hits === 'number'">知识库命中 {{ message.stats.local_hits }}</span>
        <span v-if="typeof message.stats.iterations === 'number'">迭代 {{ message.stats.iterations }}</span>
      </div>
    </div>
  </article>
</template>
