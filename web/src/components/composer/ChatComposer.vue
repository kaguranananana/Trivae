<script setup lang="ts">
/** 输入框：按对话隔离草稿与引用追问，自动增高，中文组字期间不会发送。 */
import { computed, nextTick, ref, watch } from 'vue'
import type { FollowUpQuote, FollowUpQuoteRequestDTO } from '@/types/contracts'

const props = defineProps<{
  disabled?: boolean
  busy?: boolean
  running: boolean
  calibrating?: boolean
  centered?: boolean
  contextKey?: string | object | null
}>()
const emit = defineEmits<{
  send: [query: string, accepted: () => void, quote?: FollowUpQuoteRequestDTO]
  stop: []
}>()
const draft = ref('')
const pendingQuote = ref<FollowUpQuote | null>(null)
const textarea = ref<HTMLTextAreaElement | null>(null)
const composing = ref(false)
// 草稿与待发送引用均按 scope draft / conversation key 隔离，切换对话互不串线。
const drafts = new Map<string | object, string>()
const quotes = new Map<string | object, FollowUpQuote | null>()

const quickFollowUps = [
  { label: '展开细讲', prompt: '请结合原始聊天记录，帮我再详细展开解释一下这部分内容。' },
  { label: '看群聊原讨论', prompt: '群里当时围绕这部分具体是怎么讨论的？前后有哪些人的观点或补充？' },
]

const statusText = computed(() => {
  if (props.running) {
    return props.calibrating ? '初稿已生成，正在核验来源与链接…' : '正在检索与整理…'
  }
  if (props.busy) return '正在处理中…'
  if (pendingQuote.value) return '将顺着引用线索继续查找'
  return ''
})

watch(() => props.contextKey, (key, previousKey) => {
  if (previousKey) {
    drafts.set(previousKey, draft.value)
    quotes.set(previousKey, pendingQuote.value)
  }
  draft.value = key ? drafts.get(key) ?? '' : ''
  pendingQuote.value = key ? quotes.get(key) ?? null : null
})

function resize(): void {
  const element = textarea.value
  if (!element) return
  if (!draft.value) {
    element.style.height = ''
    return
  }
  element.style.height = 'auto'
  element.style.height = `${Math.min(element.scrollHeight, 200)}px`
}
watch([draft, () => props.centered], () => { void nextTick(resize) })

function focus(): void {
  if (!props.disabled) textarea.value?.focus()
}
function setDraft(query: string): void {
  draft.value = query
  focus()
}
function setQuote(quote: FollowUpQuote): void {
  pendingQuote.value = quote
  if (props.contextKey) quotes.set(props.contextKey, quote)
  focus()
}
function clearQuote(): void {
  pendingQuote.value = null
  if (props.contextKey) quotes.set(props.contextKey, null)
}
defineExpose({ focus, setDraft, setQuote, clearQuote })

function submit(overridePrompt?: string): void {
  if (props.disabled || props.running || props.busy || composing.value) return
  const question = (overridePrompt ?? draft.value).trim()
  if (!question) return
  const submittedDraft = draft.value
  const submittedQuote = pendingQuote.value
  const submittedContext = props.contextKey

  const onAccepted = (): void => {
    if (props.contextKey === submittedContext) {
      if (!overridePrompt && draft.value === submittedDraft) draft.value = ''
      if (pendingQuote.value === submittedQuote) pendingQuote.value = null
    } else if (submittedContext) {
      if (!overridePrompt && drafts.get(submittedContext) === submittedDraft) drafts.set(submittedContext, '')
      if (quotes.get(submittedContext) === submittedQuote) quotes.set(submittedContext, null)
    }
  }

  if (submittedQuote) {
    const compactQuote = submittedQuote.text.replace(/\s+/g, ' ').trim().slice(0, 280)
    const composedQuery = `> ${compactQuote}\n\n${question}`
    const quoteDto: FollowUpQuoteRequestDTO = {
      text: submittedQuote.text,
      source_message_ordinal: submittedQuote.sourceMessageOrdinal ?? null,
      source_indices: submittedQuote.sourceIndices,
    }
    emit('send', composedQuery, onAccepted, quoteDto)
  } else {
    emit('send', question, onAccepted)
  }
  focus()
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || composing.value) return
  event.preventDefault()
  submit()
}
</script>

<template>
  <footer class="composer-footer" :class="{ 'is-centered': centered }">
    <div class="composer-box" :class="{ 'composer-disabled': disabled }">
      <div v-if="pendingQuote" class="composer-quote" data-testid="composer-quote">
        <div class="composer-quote-row">
          <div class="composer-quote-text" :title="pendingQuote.text">
            <span class="composer-quote-label">引用追问</span>
            <p>{{ pendingQuote.text }}</p>
          </div>
          <button type="button" class="composer-quote-clear" aria-label="取消引用" @click="clearQuote">×</button>
        </div>
        <div class="composer-quote-chips">
          <button
            v-for="chip in quickFollowUps"
            :key="chip.label"
            type="button"
            class="composer-quote-chip"
            :disabled="disabled || running || busy"
            @click="submit(chip.prompt)"
          >
            {{ chip.label }}
          </button>
        </div>
      </div>

      <textarea
        ref="textarea"
        v-model="draft"
        :rows="centered ? 2 : 1"
        aria-label="输入问题"
        :placeholder="disabled ? '选择聊天范围后开始提问' : pendingQuote ? '针对引用内容继续追问…' : '向 Trivae 提问…'"
        :disabled="disabled"
        @input="resize"
        @compositionstart="composing = true"
        @compositionend="composing = false"
        @keydown="onKeydown"
      />
      <div class="composer-toolbar">
        <span v-if="statusText" class="composer-context">
          <span v-if="running" class="composer-live-dot" aria-hidden="true" />
          {{ statusText }}
        </span>
        <slot v-if="!statusText" />
        <button
          v-if="running"
          type="button"
          class="send-button stop-button"
          aria-label="停止生成"
          title="停止生成（Esc）"
          @click="emit('stop')"
        >
          <span class="stop-square" />
        </button>
        <button
          v-else
          type="button"
          class="send-button"
          aria-label="发送问题"
          title="发送问题"
          :disabled="disabled || busy || !draft.trim()"
          @click="submit()"
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <path d="M12 19V5m-6 6 6-6 6 6" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>
      </div>
    </div>
  </footer>
</template>
