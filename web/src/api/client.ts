import { jsonRequest, parseApiError } from '@/api/http'
import type {
  ChatModelsResponseDTO,
  ConversationDTO,
  ConversationSummaryDTO,
  DigestDetailDTO,
  DigestSummaryDTO,
  FollowUpQuoteRequestDTO,
  ReadinessDTO,
  ScopeRequest,
  SessionDTO,
  SourceContextResponseDTO,
  SourceMessagesResponseDTO,
  StreamEnvelope,
  StreamEvent,
  SystemStatusDTO,
} from '@/types/contracts'

export interface StreamHandlers {
  onEvent: (event: StreamEvent | StreamEnvelope) => void
}

export interface ConversationListSelector {
  scopeMode: 'all' | 'sessions'
  sessionId?: string
}

const resolvedOrdinals = new Map<string, number>()
const ordinalRequests = new Map<string, Promise<number>>()

export const api = {
  readiness: () => jsonRequest<ReadinessDTO>('/api/readiness'),

  models: () => jsonRequest<ChatModelsResponseDTO>('/api/models'),

  systemStatus: () => jsonRequest<SystemStatusDTO>('/api/system/status'),

  sessions: () => jsonRequest<SessionDTO[]>('/api/source-sessions'),

  digests: () => jsonRequest<{ items: DigestSummaryDTO[] }>('/api/digests'),

  digestDetail: (runId: string) => jsonRequest<DigestDetailDTO>(`/api/digests/${encodeURIComponent(runId)}`),

  /** scope 过滤后的 conversation 列表：后端先过滤再排序、limit。 */
  conversations: (
    selector: ConversationListSelector,
    limit = 100,
    query = '',
    offset = 0,
    archived = false,
  ) => {
    const params = new URLSearchParams()
    params.set('scope_mode', selector.scopeMode)
    if (selector.sessionId) params.set('session_id', selector.sessionId)
    params.set('limit', String(limit))
    if (query.trim()) params.set('query', query.trim())
    if (offset > 0) params.set('offset', String(offset))
    if (archived) params.set('archived', 'true')
    return jsonRequest<ConversationSummaryDTO[]>(`/api/conversations?${params.toString()}`)
  },

  createConversation: (scope: ScopeRequest) =>
    jsonRequest<ConversationDTO>('/api/conversations', { method: 'POST', body: JSON.stringify({ scope }) }),

  conversation: (id: string) => jsonRequest<ConversationDTO>(`/api/conversations/${id}`),

  renameConversation: (id: string, title: string) =>
    jsonRequest<ConversationDTO>(`/api/conversations/${id}`, { method: 'PATCH', body: JSON.stringify({ title }) }),

  archiveConversation: (id: string, archived: boolean) =>
    jsonRequest<ConversationDTO>(`/api/conversations/${id}`, { method: 'PATCH', body: JSON.stringify({ archived }) }),

  deleteConversation: (id: string) =>
    jsonRequest<{ status: string }>(`/api/conversations/${id}`, { method: 'DELETE' }),

  sourceContext: (
    conversationId: string,
    ordinal: number,
    sourceIndex: number,
    before = 3,
    after = 3,
  ) =>
    jsonRequest<SourceContextResponseDTO>(
      `/api/conversations/${conversationId}/messages/${ordinal}/sources/${sourceIndex}/context?before=${before}&after=${after}`,
    ),

  sourceMessages: (conversationId: string, ordinal: number) =>
    jsonRequest<SourceMessagesResponseDTO>(
      `/api/conversations/${conversationId}/messages/${ordinal}/sources/messages`,
    ),

  tracePath: (traceId: string) => jsonRequest<{ path: string }>(`/api/traces/${traceId}/path`),

  revealTrace: (traceId: string) =>
    jsonRequest<{ status: string; path: string }>(`/api/traces/${traceId}/reveal`, { method: 'POST' }),

  stopQuery: (requestId: string) =>
    jsonRequest<{ status: string }>('/api/query/stop', {
      method: 'POST',
      body: JSON.stringify({ request_id: requestId }),
    }),

  /**
   * 发送流式 Query（POST + NDJSON）。
   * 事件按 request_id 归属，store 负责写回 owner buffer；abort 真正取消 backend query。
   */
  async streamQuery(
    payload: {
      query: string
      scope: ScopeRequest
      conversation_id?: string | null
      request_id: string
      quote?: FollowUpQuoteRequestDTO
      model_profile_id?: string | null
      reasoning_effort?: string | null
      web_search_enabled?: boolean
    },
    handlers: StreamHandlers,
    signal: AbortSignal,
  ): Promise<void> {
    const response = await fetch('/api/query/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    })
    if (!response.ok) throw new Error(await parseApiError(response))
    if (!response.body) throw new Error('streaming response has no body')
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffered = ''
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffered += decoder.decode(value, { stream: true })
      let newlineIndex = buffered.indexOf('\n')
      while (newlineIndex !== -1) {
        const line = buffered.slice(0, newlineIndex)
        buffered = buffered.slice(newlineIndex + 1)
        if (line.trim()) handlers.onEvent(JSON.parse(line))
        newlineIndex = buffered.indexOf('\n')
      }
    }
    const rest = buffered.trim()
    if (rest) handlers.onEvent(JSON.parse(rest))
  },
}

export async function resolveAssistantOrdinal(
  conversationId: string,
  traceId: string,
  knownOrdinal?: number,
): Promise<number> {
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
