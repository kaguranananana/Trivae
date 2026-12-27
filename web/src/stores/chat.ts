import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'
import { api } from '@/api/client'
import { errorMessage } from '@/api/http'
import { scopeKey, selectableScopesEqual } from '@/utils/scope'
import {
  applyStreamEnd,
  applyStreamEvent,
  lastBlock,
  replayAssistantItem,
  type AssistantItem,
  type ChatItem,
  type ProcessBlock,
  type UserItem,
} from '@/stores/chatProjection'
import type {
  ChatModelSelection,
  ConversationSummaryDTO,
  FollowUpQuoteRequestDTO,
  ScopeRequest,
  StreamEnvelope,
  StreamEvent,
} from '@/types/contracts'

export type { AssistantItem, ChatItem, ProcessBlock, UserItem }

export const DRAFT_PREFIX = '__draft__:'

export function draftBufferKey(scope: ScopeRequest): string {
  return `${DRAFT_PREFIX}${scopeKey(scope)}`
}

export interface ConversationBuffer {
  key: string
  conversationId: string | null
  title: string
  scope: ScopeRequest | null
  items: ChatItem[]
  loaded: boolean
  renderTick?: number
}

interface StreamContext {
  bufferKey: string
  controller: AbortController
  startedAt: number
}

let idCounter = 0
function nextId(prefix: string): string {
  idCounter += 1
  return `${prefix}-${Date.now()}-${idCounter}`
}

function createBuffer(key: string, scope: ScopeRequest | null, title = '新的对话'): ConversationBuffer {
  return reactive({
    key,
    conversationId: key.startsWith(DRAFT_PREFIX) ? null : key,
    title,
    scope,
    items: [],
    loaded: false,
    renderTick: 0,
  })
}

function conversationTitle(detail: { messages: { role: string; content: string }[] }): string {
  const firstUser = detail.messages.find((message) => message.role === 'user')
  return firstUser ? firstUser.content.slice(0, 60) : '新的对话'
}

export const useChatStore = defineStore('chat', () => {
  const buffers = reactive<Record<string, ConversationBuffer>>({})
  const currentKey = ref<string | null>(null)
  const sendingError = ref<string | null>(null)
  const creatingConversation = ref(false)
  let navigationGeneration = 0

  /** stream 事件按 request_id 找到 owner buffer；不依赖"当前 conversation"全局变量。 */
  const streamOwners = new Map<string, string>()
  // streams 必须响应式：Send/Stop 按钮与 activeStreamRequestId 依赖它。
  const streams = reactive(new Map<string, StreamContext>())
  // 浏览器端按 rAF（~60fps）合批连续 delta 文本，避免每 token 重排。
  const pendingDeltas = new Map<string, { answer: string; thinking: string; thinkingVisibility: string | null }>()
  let rafId: number | null = null

  const currentBuffer = computed<ConversationBuffer | null>(() => {
    if (currentKey.value === null) return null
    return buffers[currentKey.value] ?? null
  })

  const activeStreamRequestId = computed<string | null>(() => {
    const key = currentKey.value
    if (key === null) return null
    for (const [requestId, context] of streams) {
      if (context.bufferKey === key) return requestId
    }
    return null
  })

  // 仅锁定当前正在建会话或当前视图已有活跃流，允许切换至其他会话并发提问。
  const busy = computed<boolean>(() => creatingConversation.value || activeStreamRequestId.value !== null)

  const streamingConversationIds = computed<Set<string>>(() => {
    const ids = new Set<string>()
    for (const context of streams.values()) {
      const buf = buffers[context.bufferKey]
      if (buf?.conversationId) ids.add(buf.conversationId)
    }
    return ids
  })

  function isBufferStreaming(bufferKey: string): boolean {
    for (const context of streams.values()) {
      if (context.bufferKey === bufferKey) return true
    }
    return false
  }

  function lastAssistant(buffer: ConversationBuffer): AssistantItem | null {
    for (let index = buffer.items.length - 1; index >= 0; index -= 1) {
      const item: ChatItem | undefined = buffer.items[index]
      if (item && item.role === 'assistant') return item
    }
    return null
  }

  function lastRunningAssistant(buffer: ConversationBuffer): AssistantItem | null {
    const assistant = lastAssistant(buffer)
    return assistant?.status === 'running' ? assistant : null
  }

  function flushPendingDeltas(onlyRequestId?: string): void {
    const targets = onlyRequestId ? (pendingDeltas.has(onlyRequestId) ? [onlyRequestId] : []) : [...pendingDeltas.keys()]
    for (const reqId of targets) {
      const delta = pendingDeltas.get(reqId)
      pendingDeltas.delete(reqId)
      if (!delta) continue
      const bufferKey = streamOwners.get(reqId)
      const buffer = bufferKey ? buffers[bufferKey] : undefined
      const assistant = buffer ? lastRunningAssistant(buffer) : null
      if (!buffer || !assistant) continue
      if (delta.thinking) {
        const block = lastBlock(assistant, 'thinking')
        if (block && block.running) {
          block.text += delta.thinking
          if (delta.thinkingVisibility && !block.visibility) block.visibility = delta.thinkingVisibility
        }
      }
      if (delta.answer) {
        assistant.answer += delta.answer
      }
      buffer.renderTick = (buffer.renderTick ?? 0) + 1
    }
    if (pendingDeltas.size === 0 && rafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafId)
      rafId = null
    }
  }

  function scheduleDeltaFlush(): void {
    if (typeof requestAnimationFrame !== 'function') {
      flushPendingDeltas()
      return
    }
    if (rafId !== null) return
    rafId = requestAnimationFrame(() => {
      rafId = null
      flushPendingDeltas()
    })
  }

  function ensureDraft(scope: ScopeRequest): ConversationBuffer {
    // 草稿按 exact scope key 隔离：A 的 create request await 期间切到 B，
    // B 绑定另一份 draft，A 创建完成后只 rename A 自己的 draft。
    const key = draftBufferKey(scope)
    let buffer = buffers[key]
    if (!buffer) {
      buffer = createBuffer(key, scope)
      buffers[key] = buffer
    } else {
      buffer.scope = scope
    }
    currentKey.value = key
    return buffer
  }

  function newChat(scope: ScopeRequest | null): void {
    navigationGeneration += 1
    // 未选择合法 Source Scope 时不产生 draft；显式失败，不回退到 all。
    if (scope === null) {
      throw new Error('cannot open a draft without a selected source scope')
    }
    ensureDraft(scope)
  }

  /** 切换 Source Scope 时只清除主区显示；buffer 与后台 stream context 全部保留。 */
  function clearDisplayed(): void {
    navigationGeneration += 1
    currentKey.value = null
  }

  function renameBufferKey(oldKey: string, newKey: string, conversationId: string): ConversationBuffer {
    const buffer = buffers[oldKey]
    if (!buffer) throw new Error('draft buffer is missing')
    buffer.key = newKey
    buffer.conversationId = conversationId
    buffers[newKey] = buffer
    if (oldKey !== newKey) delete buffers[oldKey]
    if (currentKey.value === oldKey) currentKey.value = newKey
    for (const context of streams.values()) {
      if (context.bufferKey === oldKey) context.bufferKey = newKey
    }
    for (const [requestId, ownerKey] of streamOwners) {
      if (ownerKey === oldKey) streamOwners.set(requestId, newKey)
    }
    return buffer
  }

  function cancelPendingOpen(): void {
    navigationGeneration += 1
  }

  async function openConversation(conversationId: string): Promise<boolean> {
    // 详情请求与导航意图绑定，旧请求只缓存数据，不抢回当前页面。
    const generation = ++navigationGeneration
    if (buffers[conversationId]) {
      currentKey.value = conversationId
      return true
    }
    const detail = await api.conversation(conversationId)
    const buffer = createBuffer(conversationId, detail.scope, conversationTitle(detail))
    for (const message of detail.messages) {
      if (message.role === 'user') {
        buffer.items.push({
          id: message.message_id,
          role: 'user',
          content: message.content,
          createdAt: Date.parse(message.created_at),
        })
      } else {
        buffer.items.push(replayAssistantItem(message))
      }
    }
    buffer.loaded = true
    buffers[conversationId] = buffer
    if (generation !== navigationGeneration) return false
    currentKey.value = conversationId
    return true
  }

  async function send(
    query: string,
    scope: ScopeRequest | null,
    onFinished?: (summary?: ConversationSummaryDTO | null) => void,
    onCreated?: (conversationId: string) => void,
    onAccepted?: () => void,
    quote?: FollowUpQuoteRequestDTO,
    modelSelection?: ChatModelSelection | null,
    webSearchEnabled = false,
  ): Promise<void> {
    const trimmed = query.trim()
    if (!trimmed || creatingConversation.value) return
    // Store 级双保险：未选择合法 Source Scope 时显式拒绝，绝不 fallback 到 all。
    if (scope === null) {
      sendingError.value = '请先选择一个聊天范围，再发送问题'
      return
    }
    let buffer = currentBuffer.value
    if (!buffer || !selectableScopesEqual(buffer.scope, scope)) {
      buffer = ensureDraft(scope)
    }
    if (!buffer.scope) buffer.scope = scope
    if (isBufferStreaming(buffer.key)) return

    sendingError.value = null

    if (buffer.conversationId === null) {
      creatingConversation.value = true
      try {
        const draftScope = buffer.scope
        if (!draftScope) throw new Error('draft buffer is missing its scope')
        const created = await api.createConversation(draftScope)
        renameBufferKey(buffer.key, created.conversation_id, created.conversation_id)
        onCreated?.(created.conversation_id)
      } catch (error) {
        sendingError.value = errorMessage(error)
        return
      } finally {
        creatingConversation.value = false
      }
    }

    const targetBuffer: ConversationBuffer | undefined = buffers[buffer.key]
    if (!targetBuffer) return
    const targetScope = targetBuffer.scope
    if (!targetScope) throw new Error('conversation buffer is missing its scope')
    targetBuffer.items.push({
      id: nextId('user'),
      role: 'user',
      content: trimmed,
      createdAt: Date.now(),
      ...(quote ? { quote } : {}),
    })
    const assistant: AssistantItem = reactive({
      id: nextId('assistant'),
      role: 'assistant',
      answer: '',
      blocks: [],
      status: 'running',
      sources: [],
      limitations: [],
      traceId: null,
      startedAt: Date.now(),
    })
    targetBuffer.items.push(assistant)
    targetBuffer.renderTick = (targetBuffer.renderTick ?? 0) + 1
    onAccepted?.()

    const requestId = nextId('request')
    const controller = new AbortController()
    streamOwners.set(requestId, targetBuffer.key)
    streams.set(requestId, { bufferKey: targetBuffer.key, controller, startedAt: Date.now() })
    let finalSummary: ConversationSummaryDTO | null = null

    try {
      await api.streamQuery(
        {
          query: trimmed,
          scope: targetScope,
          conversation_id: targetBuffer.conversationId,
          request_id: requestId,
          ...(quote ? { quote } : {}),
          ...(modelSelection?.profileId ? { model_profile_id: modelSelection.profileId } : {}),
          ...(modelSelection?.reasoningEffort ? { reasoning_effort: modelSelection.reasoningEffort } : {}),
          ...(webSearchEnabled ? { web_search_enabled: true } : {}),
        },
        {
          onEvent: (event) => {
            if (event.type === 'stream.end') {
              finalSummary = (event as StreamEnvelope).conversation_summary ?? null
            }
            appendEvent(requestId, event)
          },
        },
        controller.signal,
      )
    } catch (error) {
      flushPendingDeltas(requestId)
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        sendingError.value = errorMessage(error)
        assistant.status = 'error'
        assistant.blocks.push({ kind: 'error', code: null, message: sendingError.value })
        targetBuffer.renderTick = (targetBuffer.renderTick ?? 0) + 1
      }
    } finally {
      flushPendingDeltas(requestId)
      streamOwners.delete(requestId)
      streams.delete(requestId)
      if (assistant.status === 'running') assistant.status = 'error'
      assistant.durationMs = Date.now() - assistant.startedAt
      targetBuffer.renderTick = (targetBuffer.renderTick ?? 0) + 1
      onFinished?.(finalSummary)
    }
  }

  /** 唯一的 stream 写入点：按 request_id 找 owner buffer，绝不写入"当前"buffer。 */
  function appendEvent(requestId: string, event: StreamEvent | StreamEnvelope): void {
    const bufferKey = streamOwners.get(requestId)
    if (!bufferKey) return
    const buffer = buffers[bufferKey]
    if (!buffer) return
    // 高频 delta 走 rAF 合批；非 delta 边界事件前先同步刷盘保证严格因果顺序。
    if (event.type === 'answer.delta' || event.type === 'thinking.delta') {
      const streamEvent = event as StreamEvent
      const entry = pendingDeltas.get(requestId) ?? { answer: '', thinking: '', thinkingVisibility: null }
      if (streamEvent.type === 'answer.delta') {
        entry.answer += streamEvent.content ?? ''
      } else {
        entry.thinking += streamEvent.content ?? ''
        if (streamEvent.thinking_visibility && !entry.thinkingVisibility) {
          entry.thinkingVisibility = streamEvent.thinking_visibility
        }
      }
      pendingDeltas.set(requestId, entry)
      scheduleDeltaFlush()
      return
    }
    flushPendingDeltas(requestId)
    // stream.end 是权威终态；query.failed/query.aborted 可能已经先关闭 running 状态。
    const assistant = event.type === 'stream.end'
      ? lastAssistant(buffer)
      : lastRunningAssistant(buffer)
    if (event.type === 'stream.end') {
      if (assistant) {
        applyStreamEnd(assistant, event as StreamEnvelope)
        buffer.renderTick = (buffer.renderTick ?? 0) + 1
      }
      return
    }
    if (!assistant || event.type === 'stream.started') return
    applyStreamEvent(assistant, event as StreamEvent)
    buffer.renderTick = (buffer.renderTick ?? 0) + 1
  }

  /** Stop：真正取消 backend query（graceful abort），失败时主动 abort 本地连接。 */
  async function stop(requestId: string): Promise<void> {
    const context = streams.get(requestId)
    try {
      await api.stopQuery(requestId)
    } catch {
      context?.controller.abort()
    }
  }

  async function stopCurrent(): Promise<void> {
    const requestId = activeStreamRequestId.value
    if (requestId) await stop(requestId)
  }

  function closeBuffer(conversationId: string): void {
    delete buffers[conversationId]
    if (currentKey.value === conversationId) currentKey.value = null
  }

  return {
    buffers,
    currentKey,
    currentBuffer,
    activeStreamRequestId,
    streamingConversationIds,
    sendingError,
    busy,
    ensureDraft,
    newChat,
    clearDisplayed,
    cancelPendingOpen,
    openConversation,
    send,
    stopCurrent,
    appendEvent,
    closeBuffer,
  }
})
