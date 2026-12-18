<script setup lang="ts">
import { computed } from 'vue'

import { BUCKET_META } from '@/types'
import type { RecommendationItem, Recommendations } from '@/types'

const props = defineProps<{
  recommendations: Recommendations
}>()

const groups = computed(() =>
  BUCKET_META.map((meta) => ({
    ...meta,
    items: (props.recommendations?.[meta.key] ?? []) as RecommendationItem[],
  })),
)

const total = computed(() =>
  groups.value.reduce((sum, group) => sum + group.items.length, 0),
)

function itemKey(item: RecommendationItem, i: number): string {
  return `${item.college}-${item.major}-${i}`
}
</script>

<template>
  <section class="rec-panel" aria-label="志愿建议">
    <div class="rec-head">
      <h4>志愿建议 · 共 {{ total }} 条</h4>
    </div>

    <!-- 按行展示：冲一行 → 稳一行 → 保一行；每档内卡片横向排列并自动换行 -->
    <div class="rec-rows">
      <section
        v-for="group in groups"
        :key="group.key"
        class="rec-row"
        :aria-label="`${group.label}档建议`"
      >
        <div class="rec-row-head" :class="`tone-${group.tone}`">
          <span class="rec-row-title">{{ group.label }} · {{ group.items.length }} 条</span>
          <span class="rec-row-hint">{{ group.hint }}</span>
        </div>

        <div v-if="group.items.length === 0" class="rec-empty">
          本档暂无匹配院校——可以在左下角补齐位次与意向专业后重新提问。
        </div>

        <div v-else class="rec-row-items">
          <article
            v-for="(item, i) in group.items"
            :key="`${group.key}-${itemKey(item, i)}`"
            class="rec-card"
            :class="`tone-${group.tone}`"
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
      </section>
    </div>
  </section>
</template>

<style scoped>
.rec-head {
  margin-bottom: 12px;
}

.rec-rows {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.rec-row {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.rec-row-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 13.5px;
  font-weight: 700;
}

.rec-row-head.tone-chong {
  color: var(--tone-chong);
}

.rec-row-head.tone-wen {
  color: var(--tone-wen);
}

.rec-row-head.tone-bao {
  color: var(--tone-bao);
}

.rec-row-title {
  white-space: nowrap;
}

.rec-row-hint {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--text-muted);
}

/* 横铺：桌面一行 5 张左右（自动换行）；窄屏自动减列 */
.rec-row-items {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: 10px;
  align-items: stretch;
}

.rec-card {
  min-width: 0;
}

.rec-empty {
  padding: 12px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-sm);
  color: var(--text-muted);
  font-size: 12px;
  text-align: center;
}

@media (max-width: 900px) {
  .rec-rows {
    gap: 14px;
  }

  .rec-row-items {
    grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
    gap: 8px;
  }
}
</style>
