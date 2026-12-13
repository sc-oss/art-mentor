<script setup lang="ts">
import { computed } from 'vue'

import { PHASE_LABELS } from '@/types'

const props = defineProps<{
  /** 已收到的 phase 节点顺序（含重复） */
  visited: string[]
  /** 当前节点 */
  current: string
  /** 当前节点提示文案 */
  message: string
  /** 已完成 / 已出错 */
  finished: boolean
  /** 后端给出的进度，如 index=1 total=8 */
  index?: number
  total?: number
}>()

function labelOf(node: string): string {
  return PHASE_LABELS[node] ?? node
}

/** 标准执行链路（自由对话链路单独展示） */
const STANDARD_STEPS = [
  'intent',
  'profile',
  'plan',
  'web_search',
  'local_rag',
  'fuse',
  'recommend',
  'finalize',
]

const steps = computed(() => {
  const visited = props.visited.filter(Boolean)
  const list = [...STANDARD_STEPS]
  // 补充检索会回到检索阶段，单独展示出来
  if (visited.includes('reflect')) list.splice(list.indexOf('web_search'), 0, 'reflect')
  if (props.current && !list.includes(props.current)) list.push(props.current)
  return list
})

const currentPosition = computed(() => {
  const position = steps.value.indexOf(props.current)
  return position < 0 ? 0 : position
})

const progress = computed(() => {
  if (props.finished) return 100
  if (props.total && props.total > 0 && props.index) {
    return Math.min(100, Math.round((props.index / props.total) * 100))
  }
  if (steps.value.length === 0) return 0
  return Math.min(100, Math.round(((currentPosition.value + 1) / steps.value.length) * 100))
})

const activeLabel = computed(() => (props.current ? labelOf(props.current) : '准备中'))

function stepState(node: string): 'done' | 'active' | 'pending' {
  if (props.current === node) return props.finished ? 'done' : 'active'
  const nodeIndex = steps.value.indexOf(node)
  const currentIndex = currentPosition.value
  if (nodeIndex < currentIndex) return 'done'
  return 'pending'
}
</script>

<template>
  <section class="phase-timeline" aria-label="执行进度" role="status" aria-live="polite">
    <div class="phase-head">
      <span>
        执行阶段 <strong>{{ activeLabel }}</strong>
      </span>
      <span v-if="index && total">{{ index }} / {{ total }}</span>
      <span v-else-if="finished">已完成</span>
    </div>

    <ol class="phase-track">
      <li
        v-for="node in steps"
        :key="node"
        class="phase-step"
        :class="stepState(node)"
        :aria-current="current === node ? 'step' : undefined"
      >
        <span class="marker" aria-hidden="true"></span>
        <span>{{ labelOf(node) }}</span>
      </li>
    </ol>

    <div class="phase-progress" aria-hidden="true">
      <span :style="{ width: `${progress}%` }"></span>
    </div>

    <p v-if="message" class="phase-message">{{ message }}</p>
  </section>
</template>
