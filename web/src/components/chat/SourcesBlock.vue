<script setup lang="ts">
/**
 * 回答底部的消息来源胶囊：点击打开右侧分栏检视器。
 */
import type { SourceItem } from '@/types/contracts'

const props = defineProps<{
  sources: SourceItem[]
  active?: boolean
}>()
const emit = defineEmits<{ open: [index: number | null, trigger?: HTMLElement] }>()
</script>

<template>
  <button
    v-if="props.sources.length > 0"
    type="button"
    class="sources-trigger"
    :class="{ active: props.active }"
    :aria-expanded="Boolean(props.active)"
    @click="emit('open', null, $event.currentTarget as HTMLElement)"
  >
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
      <path d="M5.5 4.5h9a1.5 1.5 0 0 1 1.5 1.5v8a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 4 14V6a1.5 1.5 0 0 1 1.5-1.5Z" />
      <path d="M7.5 8.5h5M7.5 11.5h3.5" stroke-linecap="round" />
    </svg>
    <span>来源 · {{ props.sources.length }}</span>
  </button>
</template>
