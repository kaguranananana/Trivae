<script setup lang="ts">
/**
 * 右侧分栏消息来源检视器（单来源聚焦视图）：
 * 上方提供紧凑的来源切换条，下方直接展示当前选中来源的完整上下文聊天流，
 * 命中原消息深色高亮、前后上下文浅色弱化，不再重复渲染摘录与原文。
 */
import { computed, nextTick, reactive, ref, watch } from 'vue'
import type { ContextMessageDTO, SourceContextResponseDTO, SourceInspectionTarget, SourceItem } from '@/types/contracts'
import { api } from '@/api/client'
import { isHttpUrl } from '@/utils/markdown'

const props = defineProps<{
  target: SourceInspectionTarget
  isNarrow?: boolean
}>()
const emit = defineEmits<{ close: []; select: [index: number] }>()

interface SourceContextState {
  loading: boolean
  error: string | null
  messages: ContextMessageDTO[]
  outerBefore: ContextMessageDTO[]
  outerAfter: ContextMessageDTO[]
  loaded: boolean
}

const search = ref('')
const detailScroll = ref<HTMLElement | null>(null)
const closeButton = ref<HTMLButtonElement | null>(null)

// 按 turnId:sourceIndex 缓存已成功加载的完整上下文；失败状态不永久缓存。
const contextCache = reactive<Record<string, SourceContextState>>({})
const resolvedOrdinals = new Map<string, number>()
const ordinalRequests = new Map<string, Promise<number>>()

const filteredSources = computed(() => {
  const term = search.value.trim().toLocaleLowerCase()
  if (!term) return props.target.sources
  return props.target.sources.filter((item) =>
    `${item.index} ${item.snapshot?.author_display ?? ''} ${item.snapshot?.session_display ?? ''} ${item.snapshot?.excerpt ?? ''} ${item.title ?? ''} ${item.site_name ?? ''} ${item.url ?? ''} ${item.excerpt ?? ''} ${item.locator ?? ''}`
      .toLocaleLowerCase()
      .includes(term),
  )
})

const activeIndex = computed<number | null>(() => {
  const requested = props.target.selectedIndex
  if (requested !== null && props.target.sources.some((s) => s.index === requested)) {
    return requested
  }
  return filteredSources.value[0]?.index ?? props.target.sources[0]?.index ?? null
})

const activeSource = computed<SourceItem | null>(() => {
  if (activeIndex.value === null) return null
  return props.target.sources.find((s) => s.index === activeIndex.value) ?? null
})

function cacheKey(turnId: string, index: number): string {
  return `${turnId}:${index}`
}

const activeState = computed<SourceContextState | null>(() => {
  if (!activeSource.value) return null
  return contextCache[cacheKey(props.target.turnId, activeSource.value.index)] ?? null
})

const canLoadCanonical = computed(
  () => Boolean(activeSource.value?.kind === 'message' && props.target.conversationId && props.target.traceId),
)

async function resolveOrdinal(conversationId: string, traceId: string, knownOrdinal?: number): Promise<number> {
  if (knownOrdinal !== undefined) return knownOrdinal
  const key = `${conversationId}:${traceId}`
  const cached = resolvedOrdinals.get(key)
  if (cached !== undefined) return cached
  let inflight = ordinalRequests.get(key)
  if (!inflight) {
    inflight = (async () => {
      const conversation = await api.conversation(conversationId)
      const message = conversation.messages.find((msg) => msg.role === 'assistant' && msg.trace_id === traceId)
      if (!message) throw new Error('这一轮回答尚未保存，无法定位原消息。')
      resolvedOrdinals.set(key, message.ordinal)
      return message.ordinal
    })()
    ordinalRequests.set(key, inflight)
  }
  try {
    return await inflight
  } finally {
    ordinalRequests.delete(key)
  }
}

async function loadContext(sourceIndex: number, force = false): Promise<void> {
  const { turnId, conversationId, traceId, messageOrdinal } = props.target
  if (!conversationId || !traceId) return
  const key = cacheKey(turnId, sourceIndex)
  const existing = contextCache[key]
  if (!force && existing && (existing.loaded || existing.loading)) return

  const state: SourceContextState = reactive({
    loading: true,
    error: null,
    messages: [],
    outerBefore: [],
    outerAfter: [],
    loaded: false,
  })
  contextCache[key] = state

  try {
    const ordinal = await resolveOrdinal(conversationId, traceId, messageOrdinal)
    const result: SourceContextResponseDTO = await api.sourceContext(conversationId, ordinal, sourceIndex, 3, 3)
    const target = result.messages.find((msg) => msg.is_target)
    if (!target) throw new Error('来源读取结果中没有对应的原消息。')
    state.messages = result.messages
    state.outerBefore = result.outer_before ?? []
    state.outerAfter = result.outer_after ?? []
    state.loaded = true
  } catch (error) {
    state.error = error instanceof Error ? error.message : String(error)
  } finally {
    state.loading = false
  }

  if (state.loaded && activeIndex.value === sourceIndex && props.target.turnId === turnId) {
    await nextTick()
    scrollTargetIntoView()
  }
}

function scrollTargetIntoView(): void {
  const container = detailScroll.value
  if (!container) return
  const targetEl = container.querySelector<HTMLElement>('[data-source-target="true"]')
  targetEl?.scrollIntoView({ block: 'center' })
}

watch(
  () => [props.target.turnId, activeSource.value?.index, props.target.conversationId, props.target.traceId] as const,
  ([, index]) => {
    if (index === undefined || !activeSource.value) return
    if (activeSource.value.kind === 'message' && props.target.conversationId && props.target.traceId) {
      void loadContext(index)
    }
  },
  { immediate: true },
)

watch(
  () => props.target.turnId,
  () => {
    search.value = ''
  },
)

function selectSource(index: number): void {
  emit('select', index)
}

function sourceChipLabel(item: SourceItem): string {
  if (item.kind === 'message' && item.snapshot?.author_display) {
    return item.snapshot.author_display
  }
  if (item.kind === 'web') {
    return item.site_name || item.title || `网页 ${item.index}`
  }
  if (item.kind === 'structured' && item.locator) {
    return item.locator
  }
  return `来源 ${item.index}`
}

function relationLabel(relation: string): string {
  return ({ supports: '支持', contradicts: '相反观点', context: '背景' } as Record<string, string>)[relation] ?? relation
}

function formatTimestamp(timestampMs?: number | null): string {
  if (timestampMs === null || timestampMs === undefined) return '未知'
  return new Date(timestampMs).toLocaleString('zh-CN', { hour12: false })
}

function sourceFilename(path: string): string {
  return path.split(/[\\/]/).pop() ?? path
}

defineExpose({ focusClose: () => closeButton.value?.focus() })
</script>

<template>
  <aside
    class="source-pane"
    aria-label="回答的消息来源"
    :role="isNarrow ? 'dialog' : 'complementary'"
    :aria-modal="isNarrow ? true : undefined"
  >
    <header class="source-pane-header">
      <div class="source-pane-title">
        <h2>消息来源 <span>{{ target.sources.length }}</span></h2>
      </div>
      <button
        ref="closeButton"
        type="button"
        class="source-pane-close"
        aria-label="关闭来源面板"
        title="关闭来源面板（Esc）"
        @click="emit('close')"
      >
        ×
      </button>
    </header>

    <div class="source-selector-bar">
      <input
        v-if="target.sources.length > 4"
        v-model="search"
        type="search"
        class="source-selector-search"
        aria-label="筛选来源"
        placeholder="按编号、作者或内容筛选…"
        autocomplete="off"
      />
      <div class="source-selector-pills" role="tablist" aria-label="切换消息来源">
        <button
          v-for="item in filteredSources"
          :key="item.index"
          type="button"
          role="tab"
          class="source-pill"
          :class="{ active: activeIndex === item.index }"
          :aria-selected="activeIndex === item.index"
          @click="selectSource(item.index)"
        >
          <span class="source-pill-index">[{{ item.index }}]</span>
          <span class="source-pill-label">{{ sourceChipLabel(item) }}</span>
        </button>
      </div>
      <p v-if="!filteredSources.length" class="source-empty-hint" role="status">没有匹配的来源</p>
    </div>

    <div ref="detailScroll" class="source-pane-scroll">
      <div v-if="activeSource" class="source-detail" data-testid="source-detail">
        <div class="source-meta-bar">
          <span class="source-meta-index">[{{ activeSource.index }}]</span>
          <template v-if="activeSource.kind === 'message' && activeSource.snapshot">
            <span class="source-meta-author">{{ activeSource.snapshot.author_display ?? '未知发送者' }}</span>
            <span class="source-meta-sub">{{ activeSource.snapshot.session_display }}</span>
            <span class="source-meta-sub">
              {{ activeSource.snapshot.forward ? '转发到本群：' : '' }}{{ formatTimestamp(activeSource.snapshot.timestamp_ms) }}
            </span>
          </template>
          <template v-else-if="activeSource.kind === 'web'">
            <span class="source-meta-author">{{ activeSource.site_name || '外部网页' }}</span>
            <span v-if="activeSource.fetched_at" class="source-meta-sub">{{ activeSource.fetched_at }}</span>
            <span v-if="activeSource.from_cache" class="source-meta-sub">缓存命中</span>
          </template>
          <template v-else-if="activeSource.kind === 'structured'">
            <span class="font-mono text-xs text-default">{{ activeSource.locator_kind }}:{{ activeSource.locator }}</span>
          </template>
          <template v-else>
            <span class="source-meta-sub">来源不可用</span>
          </template>
          <span v-for="relation in activeSource.relations" :key="relation" class="source-relation-tag">
            {{ relationLabel(relation) }}
          </span>
        </div>

        <div v-if="activeSource.snapshot?.unexpanded_forward_paths?.length" class="source-warning-box">
          <p>部分转发节点未展开，导出 messages=[]；预览不能代表缺失正文。</p>
          <p v-for="path in activeSource.snapshot.unexpanded_forward_paths" :key="path" class="break-all">{{ path }}</p>
        </div>

        <template v-if="activeSource.kind === 'message'">
          <div v-if="canLoadCanonical && activeState?.loading" class="source-loading" role="status">
            正在读取完整消息与群聊上下文…
          </div>

          <div v-else-if="canLoadCanonical && activeState?.error" class="source-error-box">
            <p class="text-error" role="alert">{{ activeState.error }}</p>
            <button type="button" class="source-reread" @click="loadContext(activeSource.index, true)">重新读取</button>
            <blockquote v-if="activeSource.snapshot" class="source-excerpt mt-3">
              “{{ activeSource.snapshot.excerpt }}”
            </blockquote>
          </div>

          <div v-else-if="activeState?.loaded" class="source-context-stream">
            <template v-if="activeState.outerBefore.length">
              <div class="source-zone-label">转发前的群聊对话</div>
              <article
                v-for="msg in activeState.outerBefore"
                :key="msg.internal_message_id"
                class="source-ctx-msg is-context"
              >
                <div class="source-ctx-header">
                  <span class="source-ctx-sender">{{ msg.sender ?? '未知发送者' }}</span>
                  <span class="source-ctx-time">{{ formatTimestamp(msg.timestamp) }}</span>
                </div>
                <p class="source-ctx-body">{{ msg.content }}</p>
              </article>
            </template>

            <div v-if="activeState.outerBefore.length || activeState.outerAfter.length" class="source-zone-label">
              转发消息内容
            </div>

            <article
              v-for="msg in activeState.messages"
              :key="msg.internal_message_id"
              class="source-ctx-msg"
              :class="msg.is_target ? 'is-target' : 'is-context'"
              :data-source-target="msg.is_target ? 'true' : undefined"
            >
              <div class="source-ctx-header">
                <span class="source-ctx-sender">{{ msg.sender ?? '未知发送者' }}</span>
                <span class="source-ctx-time">{{ formatTimestamp(msg.timestamp) }}</span>
                <span v-if="msg.is_target" class="source-hit-tag">命中原消息</span>
              </div>
              <p :data-source-content="msg.is_target ? '' : undefined" class="source-ctx-body">{{ msg.content }}</p>
            </article>

            <template v-if="activeState.outerAfter.length">
              <div class="source-zone-label">转发后的群聊对话</div>
              <article
                v-for="msg in activeState.outerAfter"
                :key="msg.internal_message_id"
                class="source-ctx-msg is-context"
              >
                <div class="source-ctx-header">
                  <span class="source-ctx-sender">{{ msg.sender ?? '未知发送者' }}</span>
                  <span class="source-ctx-time">{{ formatTimestamp(msg.timestamp) }}</span>
                </div>
                <p class="source-ctx-body">{{ msg.content }}</p>
              </article>
            </template>
          </div>

          <div v-else-if="activeSource.snapshot" class="source-context-stream">
            <article class="source-ctx-msg is-target" data-source-target="true">
              <div class="source-ctx-header">
                <span class="source-ctx-sender">{{ activeSource.snapshot.author_display ?? '未知发送者' }}</span>
                <span class="source-ctx-time">{{ formatTimestamp(activeSource.snapshot.timestamp_ms) }}</span>
                <span class="source-hit-tag">命中原消息</span>
              </div>
              <p class="source-ctx-body">{{ activeSource.snapshot.excerpt }}</p>
              <p v-if="activeSource.snapshot.excerpt_truncated" class="source-meta-sub mt-1">以上为原消息摘录。</p>
              <p v-if="activeSource.snapshot.excerpt_offset" class="source-meta-sub mt-1">
                摘录从原文第 {{ activeSource.snapshot.excerpt_offset + 1 }} 个字符开始。
              </p>
            </article>
          </div>

          <details v-if="activeSource.snapshot?.forward" class="source-provenance-details">
            <summary>转发溯源详情</summary>
            <div class="source-provenance-body">
              <p>原始发送：{{ formatTimestamp(activeSource.snapshot.forward.original_timestamp) }}</p>
              <p>
                内部消息 ID：{{ activeSource.snapshot.source_message_id ?? '未知' }} · 发送者 ID：{{ activeSource.snapshot.sender_platform_id ?? '未知' }}
                <template v-if="activeSource.snapshot.sender_uin"> · QQ：{{ activeSource.snapshot.sender_uin }}</template>
              </p>
              <p>
                外层消息：{{ activeSource.snapshot.forward.root_message_id }}
                <template v-if="activeSource.snapshot.forward.root_source_message_id">（原始 ID：{{ activeSource.snapshot.forward.root_source_message_id }}）</template>
              </p>
              <p>直接父消息：{{ activeSource.snapshot.forward.parent_message_id }}</p>
              <p>嵌套位置：{{ activeSource.snapshot.forward.path }}</p>
              <p v-if="activeSource.snapshot.forward.source_file">
                来源文件：{{ sourceFilename(activeSource.snapshot.forward.source_file) }} · messages[{{ activeSource.snapshot.forward.source_record_index ?? '?' }}].{{ activeSource.snapshot.forward.path }}
              </p>
            </div>
          </details>
        </template>

        <div v-else-if="activeSource.kind === 'web'" class="source-web-card" data-testid="source-web-detail">
          <h3 class="source-web-title">{{ activeSource.title || activeSource.site_name || '外部网页' }}</h3>
          <a
            v-if="activeSource.url && isHttpUrl(activeSource.url)"
            :href="activeSource.url"
            target="_blank"
            rel="noopener noreferrer"
            class="source-web-link"
          >
            {{ activeSource.url }} ↗
          </a>
          <span v-else-if="activeSource.url" class="source-web-link">{{ activeSource.url }}</span>
          <p v-if="activeSource.excerpt" class="source-web-excerpt">{{ activeSource.excerpt }}</p>
        </div>

        <div v-else-if="activeSource.kind === 'structured'" class="source-structured-box">
          <pre>{{ JSON.stringify(activeSource.value, null, 2) }}</pre>
        </div>
      </div>
    </div>
  </aside>
</template>
