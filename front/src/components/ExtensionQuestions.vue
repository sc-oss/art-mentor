<script setup lang="ts">
defineProps<{
  questions: string[]
}>()

const emit = defineEmits<{
  (e: 'pick', text: string): void
}>()
</script>

<template>
  <section v-if="questions.length > 0" class="ext-questions" aria-label="扩展性问题提示">
    <p class="ext-title">扩展提问</p>
    <div class="ext-list">
      <button
        v-for="(question, index) in questions"
        :key="`${index}-${question}`"
        class="ext-chip"
        type="button"
        :aria-label="`扩展提问：${question}`"
        @click="emit('pick', question)"
      >
        <span class="ext-icon" aria-hidden="true">✦</span>{{ question }}
      </button>
    </div>
  </section>
</template>

<style scoped>
.ext-questions {
  margin: 2px 0 24px 44px;
  padding: 14px 16px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--surface-2);
}

.ext-title {
  margin: 0 0 10px;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: var(--text-soft);
}

.ext-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.ext-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 13px;
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface);
  color: var(--text-soft);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.5;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--transition), color var(--transition), transform var(--transition);
}

.ext-chip:hover {
  border-color: var(--coral-500);
  color: var(--coral-600);
  transform: translateY(-1px);
}

.ext-icon {
  flex: 0 0 auto;
  color: var(--indigo-600);
  font-size: 12px;
}

@media (max-width: 900px) {
  .ext-questions {
    margin-left: 0;
    padding: 12px;
  }

  .ext-chip {
    width: 100%;
  }
}
</style>
