<script setup lang="ts">
import { computed } from 'vue'

import RecommendationPanel from '@/components/RecommendationPanel.vue'
import type { Recommendations, UiMessage } from '@/types'
import { markdownToHtml } from '@/utils/markdown'

const props = defineProps<{
  message: UiMessage
}>()

const isUser = computed(() => props.message.role === 'user')

const recommendations = computed<Recommendations | undefined>(() => props.message.recommendations)

const recommendationTotal = computed(() => {
  const recs = recommendations.value
  if (!recs) return 0
  return ['chong', 'wen', 'bao'].reduce((sum, key) => {
    const items = recs[key] as unknown
    return sum + (Array.isArray(items) ? items.length : 0)
  }, 0)
})

const html = computed(() => markdownToHtml(props.message.content ?? '', { citations: false }))
</script>

<template>
  <article class="message-row" :class="isUser ? 'role-user' : 'role-assistant'">
    <div class="avatar" aria-hidden="true">{{ isUser ? '你' : 'AI' }}</div>
    <div class="message-body">
      <div
        class="bubble markdown-body"
        :class="{ 'is-error': message.error }"
        v-html="html"
      ></div>

      <RecommendationPanel
        v-if="!isUser && recommendations && recommendationTotal > 0"
        :recommendations="recommendations"
      />
    </div>
  </article>
</template>
