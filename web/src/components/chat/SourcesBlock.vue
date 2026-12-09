<script setup lang="ts">
/**
 * 回答底部的消息来源入口条：点击打开右侧分栏检视器，不再内嵌模态遮罩弹窗。
 */
import type { SourceItem } from '@/types/contracts'

const props = defineProps<{
  sources: SourceItem[]
  active?: boolean
}>()
const emit = defineEmits<{ open: [index: number | null, trigger?: HTMLElement] }>()
</script>

<template>
  <div v-if="props.sources.length > 0" class="sources-trigger-wrap">
    <button
      type="button"
      class="sources-trigger"
      :class="{ active: props.active }"
      :aria-expanded="Boolean(props.active)"
      @click="emit('open', null, $event.currentTarget as HTMLElement)"
    >
      <span class="sources-trigger-dot" aria-hidden="true" />
      <span>查看消息来源 · {{ props.sources.length }}</span>
      <span class="sources-trigger-arrow" aria-hidden="true">→</span>
    </button>
  </div>
</template>
