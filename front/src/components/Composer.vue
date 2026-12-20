<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from 'vue'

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
  resize()
}

function onSubmit() {
  if (props.streaming) return
  if (!props.modelValue.trim() || !props.canSend) return
  emit('submit')
}

function onStop() {
  emit('stop')
}

/** 输入框随内容自动增高（最多 200px，超出内部滚动） */
function resize() {
  const el = textareaRef.value
  if (!el) return
  el.style.height = 'auto'
  // +2px 抵消 line-height 取整导致的 1~2px 溢出，避免单行时出现内部滚动条
  el.style.height = `${Math.min(el.scrollHeight + 2, 200)}px`
}

/** 供父组件（追问 chips / 起手问题）聚焦输入框 */
async function focus() {
  await nextTick()
  textareaRef.value?.focus()
}

watch(
  () => props.modelValue,
  () => {
    void nextTick(resize)
  },
)

onMounted(resize)

defineExpose({ focus })
</script>

<template>
  <div class="chat-composer">
    <div class="chat-composer-box">
      <textarea
        ref="textareaRef"
        class="chat-input"
        :value="modelValue"
        :disabled="streaming"
        rows="1"
        placeholder="说说你的分数、科类和意向专业（如湖南美术生）"
        aria-label="输入你的志愿填报问题"
        @input="onInput"
        @keydown.enter.exact.prevent="onSubmit"
      ></textarea>
      <button
        v-if="streaming"
        class="chat-send-btn stop"
        type="button"
        aria-label="停止生成"
        title="停止生成"
        @click="onStop"
      >
        ■
      </button>
      <button
        v-else
        class="chat-send-btn"
        type="button"
        aria-label="发送问题"
        title="发送（Windows/Linux 可用 Enter；移动端用换行按钮）"
        :disabled="!canSend || !modelValue.trim()"
        @click="onSubmit"
      >
        ↑
      </button>
    </div>
    <div class="chat-composer-hint">
      <span>Enter 发送 · Shift + Enter 换行</span>
      <span>回答基于联网检索 + 本地知识库，重要信息请以院校官方招生章程为准</span>
    </div>
  </div>
</template>

<style scoped>
.chat-composer {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.chat-composer-box {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  padding: 8px 8px 8px 16px;
  border: 1px solid var(--border);
  border-radius: 22px;
  background: var(--surface);
  box-shadow: var(--shadow-soft);
  transition: border-color var(--transition), box-shadow var(--transition);
}

.chat-composer-box:focus-within {
  border-color: var(--indigo-500);
  box-shadow: 0 0 0 3px rgba(75, 91, 199, 0.12);
}

.chat-input {
  flex: 1;
  min-width: 0;
  min-height: 30px;
  max-height: 200px;
  padding: 8px 0;
  border: none;
  background: transparent;
  color: var(--text);
  font: inherit;
  font-size: 15px;
  line-height: 1.6;
  resize: none;
  outline: none;
  overflow-y: auto;
  scrollbar-width: thin;
}

.chat-input::placeholder {
  color: var(--text-muted);
}

.chat-input:disabled {
  opacity: 0.65;
}

.chat-send-btn {
  flex: 0 0 auto;
  width: 36px;
  height: 36px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: none;
  border-radius: 50%;
  background: var(--indigo-600);
  color: #fff;
  font-size: 16px;
  font-weight: 700;
  line-height: 1;
  cursor: pointer;
  transition: background var(--transition), transform var(--transition);
}

.chat-send-btn:hover:not(:disabled) {
  background: var(--indigo-700);
  transform: translateY(-1px);
}

.chat-send-btn:disabled {
  opacity: 0.35;
  background: var(--indigo-500);
  cursor: not-allowed;
  transform: none;
}

.chat-send-btn.stop {
  background: var(--coral-600);
}

.chat-send-btn.stop:hover {
  background: var(--coral-500);
}

.chat-composer-hint {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 4px 14px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-muted);
  text-align: center;
}

@media (max-width: 640px) {
  /* iOS 输入框字号 < 16px 会触发自动放大 */
  .chat-input {
    font-size: 16px;
  }

  .chat-composer-hint {
    font-size: 10.5px;
  }
}
</style>
