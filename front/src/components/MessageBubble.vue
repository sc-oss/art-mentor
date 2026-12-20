<script setup lang="ts">
import { computed } from 'vue'

import RecommendationPanel from '@/components/RecommendationPanel.vue'
import type { Recommendations, UiMessage } from '@/types'
import { sanitizeLegacyAnswer, splitDisclaimer } from '@/utils/legacy'
import { markdownToHtml } from '@/utils/markdown'

const props = defineProps<{
  message: UiMessage
  userAvatar?: string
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

/** 历史里的旧版长回答做展示层清理；新回答不含旧标记，原样展示 */
const parsedAnswer = computed(() => {
  if (isUser.value) {
    return { content: props.message.content ?? '', disclaimer: '', disclaimerTitle: '' }
  }
  return splitDisclaimer(sanitizeLegacyAnswer(props.message.content ?? ''))
})

const displayContent = computed(() => parsedAnswer.value.content)
const disclaimer = computed(() => parsedAnswer.value.disclaimer)
const disclaimerTitle = computed(() => parsedAnswer.value.disclaimerTitle)

const html = computed(() => markdownToHtml(displayContent.value, { citations: false }))
const disclaimerHtml = computed(() =>
  disclaimer.value ? markdownToHtml(disclaimer.value, { citations: false }) : '',
)
</script>

<template>
  <div class="message-entry">
    <article class="message-row" :class="isUser ? 'role-user' : 'role-assistant'">
      <div class="avatar" aria-hidden="true">
        <img v-if="isUser && userAvatar" :src="userAvatar" alt="" />
        <template v-else>{{ isUser ? '你' : '鲸' }}</template>
      </div>
      <div class="message-body">
        <div
          v-if="displayContent"
          class="bubble markdown-body"
          :class="{ 'is-error': message.error }"
          v-html="html"
        ></div>
      </div>
    </article>

    <!-- 推荐卡片：宽幅横铺（不再受气泡宽度限制） -->
    <div
      v-if="!isUser && recommendations && recommendationTotal > 0"
      class="message-extra recommendations-wide"
    >
      <RecommendationPanel :recommendations="recommendations" />
    </div>

    <!-- 数据与合规提示：放在最下方 -->
    <div v-if="!isUser && disclaimer" class="message-extra disclaimer-row">
      <div class="message-disclaimer">
        <strong v-if="disclaimerTitle" class="disclaimer-title">{{ disclaimerTitle }}</strong>
        <div class="disclaimer-text" v-html="disclaimerHtml"></div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.message-entry {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-bottom: 20px;
}

.message-entry > .message-row {
  margin-bottom: 0;
}

.message-extra {
  min-width: 0;
}

/* 与助手气泡左缘对齐（头像 34px + 间距 10px） */
.recommendations-wide,
.disclaimer-row {
  padding-left: 44px;
}

.message-disclaimer {
  padding: 10px 12px;
  border-left: 3px solid var(--border-strong);
  border-radius: 0 10px 10px 0;
  background: var(--surface-2);
  color: var(--text-muted);
  font-size: 12px;
  line-height: 1.7;
}

.disclaimer-title {
  display: block;
  margin-bottom: 3px;
  color: var(--text-soft);
  font-size: 12px;
}

.disclaimer-text :deep(p) {
  margin: 0;
}

.disclaimer-text :deep(p + p) {
  margin-top: 6px;
}

@media (max-width: 900px) {
  .recommendations-wide,
  .disclaimer-row {
    padding-left: 0;
  }
}
</style>
