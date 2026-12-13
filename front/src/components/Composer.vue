<script setup lang="ts">
import { nextTick, ref } from 'vue'

const props = defineProps<{
  modelValue: string
  /** 正在生成 */
  streaming: boolean
  /** 是否可发送（后端就绪等条件由父组件判断） */
  canSend: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
  (e: 'submit'): void
  (e: 'stop'): void
}>()

const textareaRef = ref<HTMLTextAreaElement | null>(null)

function onInput(event: Event) {
  const target = event.target as HTMLTextAreaElement
  emit('update:modelValue', target.value)
}

function onSubmit() {
  if (props.streaming) return
  if (!props.modelValue.trim() || !props.canSend) return
  emit('submit')
}

function onStop() {
  emit('stop')
}

/** 供父组件（追问 chips / 起手问题）聚焦输入框 */
async function focus() {
  await nextTick()
  textareaRef.value?.focus()
}

defineExpose({ focus })
</script>

<template>
  <div class="composer">
    <p class="tips-banner" role="note">
      支持语音输入：把手机 / 输入法的语音转写结果直接粘贴到这里即可，系统会自动识别省份、分数与意向专业。
    </p>
    <div class="composer-row">
      <textarea
        ref="textareaRef"
        class="composer-input"
        :value="modelValue"
        :disabled="streaming"
        rows="3"
        placeholder="例如：我是河南美术生，统考235分、文化课480分，想学视觉传达设计，帮我推荐院校（Enter 发送 / Shift+Enter 换行）"
        aria-label="输入你的志愿填报问题"
        @input="onInput"
        @keydown.enter.exact.prevent="onSubmit"
      ></textarea>
      <button
        v-if="streaming"
        class="send-btn stop"
        type="button"
        aria-label="停止生成"
        @click="onStop"
      >
        停止
      </button>
      <button
        v-else
        class="send-btn"
        type="button"
        aria-label="发送问题"
        :disabled="!canSend || !modelValue.trim()"
        @click="onSubmit"
      >
        发送
      </button>
    </div>
    <div class="composer-hint">
      <span><kbd>Enter</kbd> 发送 · <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行</span>
      <span>回答基于联网检索 + 本地知识库，重要信息请以院校官方招生章程为准</span>
    </div>
  </div>
</template>
