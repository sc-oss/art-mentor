<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'

import type { SourceItem } from '@/types'

const props = defineProps<{
  sources: SourceItem[]
  /** 当前被点击的引用 ID，用于高亮对应来源 */
  activeCite?: string
}>()

const highlighted = ref('')
const itemRefs = new Map<string, HTMLElement>()
let timer: number | null = null

const index = computed(() => {
  const map = new Map<string, number>()
  props.sources.forEach((item, i) => {
    map.set(item.source_id, i + 1)
  })
  return map
})

const webCount = computed(() => props.sources.filter((item) => item.source_type === 'web').length)

const localCount = computed(() => props.sources.length - webCount.value)

function typeLabel(source: SourceItem): 'web' | 'local' {
  return source.source_type === 'local' ? 'local' : 'web'
}

function setItemRef(sourceId: string, el: Element | null) {
  if (el instanceof HTMLElement) itemRefs.set(sourceId, el)
  else itemRefs.delete(sourceId)
}

/** 高亮某个来源（父组件在引用点击时调用），并把该来源滚动到可视区域 */
function focusSource(sourceId: string) {
  highlighted.value = sourceId
  if (timer !== null) window.clearTimeout(timer)
  timer = window.setTimeout(() => {
    highlighted.value = ''
  }, 2600)
  itemRefs.get(sourceId)?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
}

onBeforeUnmount(() => {
  if (timer !== null) window.clearTimeout(timer)
})

defineExpose({ focusSource })
</script>

<template>
  <section class="source-list" aria-label="引用来源">
    <div class="source-list-head">
      <h4>引用来源（{{ sources.length }}）</h4>
      <span class="source-count">联网 {{ webCount }} · 知识库 {{ localCount }}</span>
    </div>
    <div class="source-items">
      <div
        v-for="source in sources"
        :key="source.source_id"
        :ref="(el) => setItemRef(source.source_id, el as Element | null)"
        class="source-item"
        :class="{
          'is-highlight': highlighted === source.source_id || activeCite === source.source_id,
        }"
        :data-source-id="source.source_id"
      >
        <span class="source-index" aria-hidden="true">{{ index.get(source.source_id) ?? '·' }}</span>
        <div class="source-main">
          <a
            v-if="source.url"
            class="source-title"
            :href="source.url"
            target="_blank"
            rel="noreferrer noopener"
            :aria-label="`打开来源：${source.title || source.url}`"
          >
            {{ source.title || source.url }}
          </a>
          <span v-else class="source-title">{{ source.title || '未命名来源' }}</span>
          <div class="source-meta">
            <span class="source-tag" :class="typeLabel(source)">
              {{ typeLabel(source) === 'web' ? '联网' : '知识库' }}
            </span>
            <span>{{ source.domain || '本地文档' }}</span>
            <span>{{ source.source_id }}</span>
          </div>
          <p v-if="source.snippet" class="source-snippet">{{ source.snippet }}</p>
        </div>
      </div>
    </div>
  </section>
</template>
