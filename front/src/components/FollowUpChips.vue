<script setup lang="ts">
defineProps<{
  /** 追问建议列表 */
  chips: string[]
}>()

const emit = defineEmits<{
  (e: 'pick', text: string): void
}>()
</script>

<template>
  <div v-if="chips.length > 0" class="chips" role="group" aria-label="追问建议">
    <button
      v-for="(chip, index) in chips"
      :key="`${index}-${chip}`"
      class="chip"
      type="button"
      :aria-label="`追问：${chip}`"
      @click="emit('pick', chip)"
    >
      <span class="chip-prefix" aria-hidden="true">追问</span>{{ chip }}
    </button>
  </div>
</template>
