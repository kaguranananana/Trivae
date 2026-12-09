<script setup lang="ts">
/**
 * 一轮 assistant 回答：
 * 运行中 = timeline 模式，过程块实时出现；完成后收拢为「执行过程」组。
 * 支持点击统一引用角标打开右侧分栏来源，以及划词/分块引用追问。
 */
import { computed, ref, watch } from 'vue'
import { useEventListener } from '@vueuse/core'
import type { AssistantItem, ProcessBlock } from '@/stores/chat'
import type { FollowUpQuote, SourceInspectionTarget } from '@/types/contracts'
import {
  buildProcessSegments,
  getProcessSegmentDurationMs,
  hasProcessSegmentError,
  isActiveProcessSegment,
} from '@/components/chat/processSegments'
import ProcessHeader from '@/components/chat/ProcessHeader.vue'
import BlockRoute from '@/components/chat/BlockRoute.vue'
import BlockPlan from '@/components/chat/BlockPlan.vue'
import BlockThinking from '@/components/chat/BlockThinking.vue'
import BlockTool from '@/components/chat/BlockTool.vue'
import SourcesBlock from '@/components/chat/SourcesBlock.vue'
import TraceFooter from '@/components/chat/TraceFooter.vue'
import { api } from '@/api/client'
import {
  extractInlineCitationIndices,
  renderMarkdown,
  splitStableMarkdownBlocks,
  stripInlineCitations,
  stripStreamingHandles,
} from '@/utils/markdown'
import {
  buildReadingHints,
  formatAnswerAndSourcesForCopy,
  readableLimitations,
  type CopyableSourceContent,
} from '@/utils/presentation'

const props = withDefaults(
  defineProps<{
    item: AssistantItem
    conversationId: string | null
    question?: string | null
    activeSourceTurnId?: string | null
    canFollowUp?: boolean
  }>(),
  {
    question: null,
    activeSourceTurnId: null,
    canFollowUp: true,
  },
)
const emit = defineEmits<{
  retry: []
  'inspect-source': [target: SourceInspectionTarget]
  'quote-followup': [quote: FollowUpQuote]
}>()

const isStreaming = computed(() => props.item.status === 'running')
const turnEl = ref<HTMLElement | null>(null)
const answerContainer = ref<HTMLElement | null>(null)

const segments = computed(() => {
  const isFoldable = (block: ProcessBlock): boolean => block.kind !== 'error'
  return buildProcessSegments(props.item.blocks, {
    isFoldable,
    mode: isStreaming.value ? 'timeline' : 'completed',
  })
})

const segmentOpen = ref<Record<string, boolean>>({})

function isOpen(index: number): boolean {
  const override = segmentOpen.value[`seg-${index}`]
  if (override !== undefined) return override
  return (
    isActiveProcessSegment(segments.value, index, isStreaming.value) ||
    hasProcessSegmentError(segments.value[index], (block) => block.kind === 'error')
  )
}

function toggleSegment(index: number): void {
  segmentOpen.value = { ...segmentOpen.value, [`seg-${index}`]: !isOpen(index) }
}

function stepCount(index: number): number {
  const segment = segments.value[index]
  return segment?.type === 'process' ? segment.blocks.length : 0
}

function blockDuration(block: ProcessBlock): number | undefined {
  if (block.kind === 'thinking') return block.durationMs ?? undefined
  if (block.kind === 'tool') return block.durationMs ?? undefined
  return undefined
}

function segmentDuration(index: number): number {
  const segment = segments.value[index]
  return segment?.type === 'process' ? getProcessSegmentDurationMs(segment, blockDuration) : 0
}

const trustedUrls = computed(() => {
  // trusted URL 只来自最终 Source snapshot，不从回答正文、excerpt 或相似文本猜测。
  const urls = new Set<string>()
  for (const source of props.item.sources) {
    for (const url of source.snapshot?.urls ?? []) {
      urls.add(url)
    }
  }
  return [...urls]
})

const streamingBlocks = computed(() => {
  if (!props.item.answer) return { stableHtml: [] as string[], tailHtml: '' }
  const cleanAnswer = isStreaming.value ? stripStreamingHandles(props.item.answer) : props.item.answer
  const { stable, tail } = splitStableMarkdownBlocks(cleanAnswer)
  const urls = trustedUrls.value
  return {
    stableHtml: stable.map((chunk) => renderMarkdown(chunk, urls)),
    tailHtml: tail ? renderMarkdown(tail, urls) : '',
  }
})
const showAnswer = computed(() => props.item.answer.length > 0)
const canRetry = computed(() => props.item.status === 'failed' || props.item.status === 'aborted' || props.item.status === 'error')
const followUpEnabled = computed(() => props.canFollowUp !== false && showAnswer.value && !isStreaming.value)

const renderedBlocks = computed(
  () =>
    props.item.answerBlocks?.map((block) => {
      const inlineCited = extractInlineCitationIndices(block.text)
      const trailingSourceIndices =
        inlineCited.size > 0
          ? block.source_indices.filter((index) => !inlineCited.has(index))
          : block.source_indices
      return {
        ...block,
        html: renderMarkdown(block.text, trustedUrls.value),
        trailingSourceIndices,
      }
    }) ?? [],
)

function openSourceInspector(index: number | null, trigger?: HTMLElement | null): void {
  if (props.item.sources.length === 0) return
  emit('inspect-source', {
    turnId: props.item.id,
    sources: props.item.sources,
    conversationId: props.conversationId,
    traceId: props.item.traceId,
    messageOrdinal: props.item.messageOrdinal,
    selectedIndex: index,
    trigger: trigger ?? null,
  })
}

function handleAnswerClick(event: MouseEvent): void {
  const target = event.target as HTMLElement | null
  const button = target?.closest<HTMLButtonElement>('button[data-cite-index]')
  if (!button) return
  const index = Number(button.dataset.citeIndex)
  if (Number.isInteger(index) && index > 0) {
    openSourceInspector(index, button)
  }
}

// ---------- 划词引用追问浮层 ----------
const selectionPopover = ref<{
  top: number
  left: number
  quote: FollowUpQuote
} | null>(null)

function extractIndicesFromRange(range: Range): number[] {
  const indices: number[] = []
  const container = answerContainer.value
  if (!container) return indices

  const addIndex = (idx: number): void => {
    if (Number.isInteger(idx) && idx > 0 && !indices.includes(idx)) indices.push(idx)
  }

  const collectBadgesIn = (root: HTMLElement): boolean => {
    let found = false
    for (const btn of root.querySelectorAll<HTMLButtonElement>('button[data-cite-index]')) {
      try {
        if (range.intersectsNode(btn)) {
          addIndex(Number(btn.dataset.citeIndex))
          found = true
        }
      } catch {
        // 某些 DOM 节点不可相交测试时忽略。
      }
    }
    return found
  }

  // 按每个与选区相交的 answer-block 分别提取：该块内命中行内角标时优先取精确角标，否则回退该块绑定来源。
  const blocks = props.item.answerBlocks
  if (blocks?.length) {
    const blockMap = new Map(blocks.map((b) => [b.block_id, b.source_indices]))
    for (const blockEl of container.querySelectorAll<HTMLElement>('section.answer-block[data-block-id]')) {
      try {
        if (!range.intersectsNode(blockEl)) continue
      } catch {
        continue
      }
      if (!collectBadgesIn(blockEl)) {
        const bound = blockEl.dataset.blockId ? blockMap.get(blockEl.dataset.blockId) : undefined
        if (bound) bound.forEach(addIndex)
      }
    }
    return indices
  }

  if (collectBadgesIn(container)) return indices
  return props.item.sources.slice(0, 5).map((s) => s.index)
}

function updateSelectionPopover(): void {
  if (!followUpEnabled.value || !answerContainer.value || !turnEl.value) {
    selectionPopover.value = null
    return
  }
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
    selectionPopover.value = null
    return
  }
  const range = selection.getRangeAt(0)
  if (!answerContainer.value.contains(range.commonAncestorContainer)) {
    selectionPopover.value = null
    return
  }
  const rawText = selection.toString().replace(/\s+/g, ' ').trim()
  if (rawText.length < 2) {
    selectionPopover.value = null
    return
  }
  const turnRect = turnEl.value.getBoundingClientRect()
  const rangeRect = range.getBoundingClientRect()
  if (rangeRect.width === 0 && rangeRect.height === 0) {
    selectionPopover.value = null
    return
  }
  const top = Math.max(0, rangeRect.top - turnRect.top - 40)
  const centerLeft = rangeRect.left - turnRect.left + rangeRect.width / 2
  const left = Math.max(64, Math.min(turnRect.width - 64, centerLeft))
  selectionPopover.value = {
    top,
    left,
    quote: {
      text: rawText.slice(0, 1200),
      sourceMessageOrdinal: props.item.messageOrdinal,
      sourceIndices: extractIndicesFromRange(range).slice(0, 10),
    },
  }
}

function triggerSelectionQuote(): void {
  const payload = selectionPopover.value?.quote
  if (!payload) return
  selectionPopover.value = null
  window.getSelection()?.removeAllRanges()
  emit('quote-followup', payload)
}

function quoteSection(block: { text: string; source_indices: number[] }): void {
  const cleaned = stripInlineCitations(block.text)
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/\*\*/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  if (!cleaned) return
  emit('quote-followup', {
    text: cleaned.slice(0, 260),
    sourceMessageOrdinal: props.item.messageOrdinal,
    sourceIndices: [...block.source_indices].slice(0, 10),
  })
}

useEventListener(document, 'selectionchange', () => {
  if (!selectionPopover.value) return
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed) selectionPopover.value = null
})

const limitations = computed(() =>
  showAnswer.value && !isStreaming.value
    ? buildReadingHints(props.item)
    : readableLimitations(props.item.limitations),
)
const copied = ref(false)
const copiedWithSources = ref(false)
const copyingWithSources = ref(false)
const copyError = ref('')
let cachedSourceContents: Map<number, CopyableSourceContent> | null = null

watch(
  () => [props.item.id, props.item.answer, props.item.sources] as const,
  () => {
    copied.value = false
    copiedWithSources.value = false
    cachedSourceContents = null
  },
)

async function copyAnswer(): Promise<void> {
  copyError.value = ''
  copied.value = false
  copiedWithSources.value = false
  try {
    await navigator.clipboard.writeText(stripInlineCitations(props.item.answer))
    copied.value = true
  } catch (error) {
    copyError.value = `复制失败：${error instanceof Error ? error.message : String(error)}`
  }
}

async function resolveFullSourceContents(): Promise<Map<number, CopyableSourceContent>> {
  if (cachedSourceContents) return cachedSourceContents
  const map = new Map<number, CopyableSourceContent>()
  const hasTruncated = props.item.sources.some(
    (source) => source.kind === 'message' && source.snapshot?.excerpt_truncated,
  )
  if (!hasTruncated || !props.conversationId) {
    return map
  }
  let ordinal = props.item.messageOrdinal
  if (ordinal === undefined && props.item.traceId) {
    const conversation = await api.conversation(props.conversationId)
    ordinal = conversation.messages.find(
      (msg) => msg.role === 'assistant' && msg.trace_id === props.item.traceId,
    )?.ordinal
  }
  if (ordinal === undefined) return map
  const response = await api.sourceMessages(props.conversationId, ordinal)
  for (const entry of response.messages) {
    map.set(entry.index, { content: entry.content, truncated: entry.truncated })
  }
  cachedSourceContents = map
  return map
}

async function copyAnswerWithSources(): Promise<void> {
  copyError.value = ''
  copied.value = false
  copiedWithSources.value = false
  copyingWithSources.value = true
  try {
    let fullContents = new Map<number, CopyableSourceContent>()
    try {
      fullContents = await resolveFullSourceContents()
    } catch {
      // 完整原文读取失败时回退到已有来源摘录，保证复制操作仍可完成。
    }
    const payload = formatAnswerAndSourcesForCopy({
      answer: props.item.answer,
      sources: props.item.sources,
      answerBlocks: props.item.answerBlocks,
      fullContentsByIndex: fullContents,
      question: props.question,
    })
    await navigator.clipboard.writeText(payload)
    copiedWithSources.value = true
  } catch (error) {
    copyError.value = `复制失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    copyingWithSources.value = false
  }
}

const statusLabel = computed(() => {
  switch (props.item.status) {
    case 'failed':
      return '回答失败'
    case 'aborted':
      return '已停止'
    case 'error':
      return '执行中断'
    default:
      return ''
  }
})
</script>

<template>
  <article ref="turnEl" class="assistant-turn" aria-label="Trivae 的回答">
    <div class="assistant-identity">
      <span class="assistant-avatar" aria-hidden="true">T</span>
      <span>Trivae</span>
      <span v-if="item.calibrating" class="assistant-working" role="status">正在核验来源与表述…</span>
      <span v-else-if="isStreaming" class="assistant-working" role="status">正在整理…</span>
    </div>

    <template v-for="(segment, index) in segments" :key="`seg-${index}`">
      <div v-if="segment.type === 'process'">
        <div
          class="rounded-xl border border-default bg-elevated/40"
          :class="{ 'border-error/50': hasProcessSegmentError(segment, (block) => block.kind === 'error') }"
        >
          <button
            class="flex w-full items-center gap-2 px-3 py-2 text-left text-xs"
            :aria-expanded="isOpen(index)"
            @click="toggleSegment(index)"
          >
            <span class="font-mono">{{ isOpen(index) ? '▼' : '▶' }}</span>
            <ProcessHeader
              :active="isActiveProcessSegment(segments, index, isStreaming)"
              :blocks="segment.blocks"
              :duration-ms="segmentDuration(index)"
            />
            <span v-if="!isActiveProcessSegment(segments, index, isStreaming)" class="text-dimmed">
              {{ stepCount(index) }} 步
            </span>
          </button>

          <div v-if="isOpen(index)" class="space-y-1 border-t border-default px-3 py-2">
            <template v-for="(block, blockIndex) in segment.blocks" :key="blockIndex">
              <BlockRoute v-if="block.kind === 'route'" :block="block" />
              <BlockPlan v-else-if="block.kind === 'plan'" :block="block" />
              <BlockThinking v-else-if="block.kind === 'thinking'" :block="block" />
              <BlockTool v-else-if="block.kind === 'tool'" :block="block" />
              <div v-else-if="block.kind === 'narration'" class="rounded-md border border-default/50 px-3 py-2 text-xs text-dimmed">
                <span class="mb-1 block text-[10px] uppercase tracking-wide">模型说明（非最终回答）</span>
                <span class="whitespace-pre-wrap">{{ block.text }}</span>
              </div>
            </template>
          </div>
        </div>
      </div>
      <div
        v-else-if="segment.type === 'visible' && segment.block.kind === 'error'"
        class="mt-2 rounded-md border border-error/40 bg-error/10 px-3 py-2 text-xs text-error"
        role="alert"
      >
        <span class="font-semibold">执行错误</span>
        <span v-if="segment.block.code" class="ml-1 font-mono">[{{ segment.block.code }}]</span>
        <div v-if="segment.block.message" class="mt-1 text-dimmed">{{ segment.block.message }}</div>
      </div>
    </template>

    <div
      v-if="showAnswer && !isStreaming && renderedBlocks.length"
      ref="answerContainer"
      class="answer-blocks"
      @click="handleAnswerClick"
      @mouseup="updateSelectionPopover"
    >
      <section
        v-for="block in renderedBlocks"
        :key="block.block_id"
        :data-block-id="block.block_id"
        class="answer-block"
      >
        <button
          v-if="followUpEnabled"
          type="button"
          class="block-followup-btn"
          aria-label="追问此节"
          title="引用此节继续追问"
          @click="quoteSection(block)"
        >
          追问此节
        </button>
        <div class="md-body" v-html="block.html" />
        <div v-if="block.trailingSourceIndices.length" class="citation-links" aria-label="本段来源">
          <span>来源</span><button v-for="index in block.trailingSourceIndices" :key="index" type="button" :aria-label="`查看来源 ${index}`" @click="openSourceInspector(index, $event.currentTarget as HTMLElement)">[{{ index }}]</button>
        </div>
      </section>
    </div>
    <div
      v-else-if="showAnswer"
      ref="answerContainer"
      class="md-body mt-3"
      @click="handleAnswerClick"
      @mouseup="updateSelectionPopover"
    >
      <div v-for="(html, idx) in streamingBlocks.stableHtml" :key="idx" v-html="html" />
      <div v-if="streamingBlocks.tailHtml" v-html="streamingBlocks.tailHtml" />
    </div>

    <div
      v-if="selectionPopover"
      class="selection-quote-popover"
      :style="{ top: `${selectionPopover.top}px`, left: `${selectionPopover.left}px` }"
    >
      <button
        type="button"
        class="selection-quote-btn"
        aria-label="引用选中内容追问"
        @mousedown.prevent
        @click="triggerSelectionQuote"
      >
        引用追问
      </button>
    </div>

    <div v-if="item.calibrating" class="answer-calibrating" role="status">
      <span class="answer-calibrating-dot" aria-hidden="true" />
      <span>正在核验来源与链接…</span>
    </div>

    <div v-if="statusLabel" class="mt-2 flex items-center gap-3 text-xs text-error">
      <span>
        {{ statusLabel }}
        <span v-if="item.interrupted">（页面刷新导致执行中断）</span>
      </span>
      <button v-if="canRetry" type="button" class="rounded border border-default px-2 py-0.5 text-default hover:bg-elevated" @click="emit('retry')">重试</button>
    </div>
    <div v-if="limitations.length" class="answer-limitations">
      <span>阅读提示</span><ul><li v-for="limitation in limitations" :key="limitation">{{ limitation }}</li></ul>
    </div>

    <SourcesBlock
      v-if="item.sources.length > 0"
      :sources="item.sources"
      :active="activeSourceTurnId === item.id"
      @open="(index, trigger) => openSourceInspector(index, trigger)"
    />
    <div v-if="showAnswer && !isStreaming" class="answer-actions">
      <button type="button" class="copy-answer" :aria-label="copied ? '已复制回答' : '复制回答'" @click="copyAnswer">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M15 8V4H4v11h4" /></svg>{{ copied ? '已复制' : '复制回答' }}
      </button>
      <button
        v-if="item.sources.length > 0"
        type="button"
        class="copy-answer"
        :disabled="copyingWithSources"
        :aria-label="copiedWithSources ? '已复制回答和命中的消息' : '复制回答和命中的消息'"
        @click="copyAnswerWithSources"
      >
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2" /><path d="M15 8V4H4v11h4" /></svg>{{ copyingWithSources ? '正在读取消息…' : copiedWithSources ? '已复制回答和消息' : '复制回答和命中的消息' }}
      </button>
      <span v-if="copyError" class="text-xs text-error" role="alert">{{ copyError }}</span>
    </div>
    <TraceFooter v-if="item.traceId" :trace-id="item.traceId" :duration-ms="item.durationMs" :limitations="item.limitations" />
  </article>
</template>
