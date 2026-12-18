<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { BUCKET_META } from '@/types'
import type { RecommendationBucket, RecommendationItem, Recommendations } from '@/types'

const props = defineProps<{
  recommendations: Recommendations
}>()

const active = ref<RecommendationBucket>('chong')

const columns = computed(() =>
  BUCKET_META.map((meta) => ({
    ...meta,
    items: (props.recommendations?.[meta.key] ?? []) as RecommendationItem[],
  })),
)

/** 后端只给了一类时，自动定位到有数据的 Tab */
const total = computed(() =>
  columns.value.reduce((sum, column) => sum + column.items.length, 0),
)

const activeColumn = computed(
  () => columns.value.find((column) => column.key === active.value) ?? columns.value[0],
)

function switchTab(key: RecommendationBucket) {
  active.value = key
}

function itemKey(item: RecommendationItem, i: number): string {
  return `${item.college}-${item.major}-${i}`
}

onMounted(() => {
  const first = columns.value.find((column) => column.items.length > 0)
  if (first) active.value = first.key
})
</script>

<template>
  <section class="rec-panel" aria-label="志愿建议">
    <div class="rec-head">
      <div>
        <h4>志愿建议 · 共 {{ total }} 条</h4>
      </div>
    </div>

    <!-- 冲 / 稳 / 保 三个 Tab -->
    <div class="rec-tabs" role="tablist" aria-label="冲稳保梯度切换">
      <button
        v-for="column in columns"
        :key="column.key"
        class="rec-tab"
        :class="[`tone-${column.tone}`, { active: active === column.key }]"
        type="button"
        role="tab"
        :aria-selected="active === column.key"
        :aria-label="`${column.label}一档，共 ${column.items.length} 条建议`"
        @click="switchTab(column.key)"
      >
        {{ column.label }}<span class="count">{{ column.items.length }}</span>
      </button>
    </div>

    <div class="rec-body">
      <div v-if="activeColumn && activeColumn.items.length === 0" class="empty-slot">
        暂无「{{ activeColumn.label }}」档建议——可以在左侧补齐位次与意向专业后重新提问。
      </div>
      <div v-else class="rec-cards">
        <article
          v-for="(item, i) in activeColumn?.items ?? []"
          :key="itemKey(item, i)"
          class="rec-card"
          :class="`tone-${activeColumn?.tone ?? 'wen'}`"
        >
          <div class="rec-card-top">
            <div>
              <div class="rec-college">{{ item.college }}</div>
              <div class="rec-major">{{ item.major }}</div>
            </div>
            <span class="rec-probability" :title="`录取概率 ${item.probability}`">
              {{ item.probability }}
            </span>
          </div>
          <div class="rec-meta">
            <span v-if="item.stage">{{ item.stage }}</span>
            <span v-if="item.refer_score">{{ item.refer_score }}</span>
          </div>
          <p v-if="item.reason" class="rec-reason">
            <span class="rec-label">理由：</span>{{ item.reason }}
          </p>
          <p v-if="item.risk" class="rec-risk">
            <span class="rec-label">风险：</span>{{ item.risk }}
          </p>
        </article>
      </div>
    </div>

    <!-- 三列总览（宽屏时展示，便于横向对比） -->
    <div v-if="total > 0" class="rec-columns">
      <div v-for="column in columns" :key="`col-${column.key}`" class="rec-column">
        <div class="rec-column-head" :class="`tone-${column.tone}`">
          <span>{{ column.label }} · {{ column.items.length }} 条</span>
        </div>
        <p class="rec-hint">{{ column.hint }}</p>
        <div v-if="column.items.length === 0" class="empty-slot">本档暂无匹配院校</div>
        <div v-else class="rec-cards">
          <article
            v-for="(item, i) in column.items"
            :key="`${column.key}-${itemKey(item, i)}`"
            class="rec-card"
            :class="`tone-${column.tone}`"
          >
            <div class="rec-card-top">
              <span class="rec-college">{{ item.college }}</span>
              <span class="rec-probability">{{ item.probability }}</span>
            </div>
            <div class="rec-major">{{ item.major }}</div>
            <div class="rec-meta">
              <span v-if="item.stage">{{ item.stage }}</span>
              <span v-if="item.refer_score">{{ item.refer_score }}</span>
            </div>
            <p v-if="item.reason" class="rec-reason">
              <span class="rec-label">理由：</span>{{ item.reason }}
            </p>
            <p v-if="item.risk" class="rec-risk">
              <span class="rec-label">风险：</span>{{ item.risk }}
            </p>
          </article>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
/* 始终横铺：冲/稳/保三列并排展示（不再用 Tab 隐藏）；窄屏改为横向滑动查看 */
.rec-tabs,
.rec-body {
  display: none;
}

.rec-columns {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

@media (max-width: 900px) {
  .rec-columns {
    grid-template-columns: none;
    grid-auto-flow: column;
    grid-auto-columns: minmax(250px, 82vw);
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    scroll-snap-type: x proximity;
    padding-bottom: 6px;
  }

  .rec-column {
    scroll-snap-align: start;
  }
}
</style>
