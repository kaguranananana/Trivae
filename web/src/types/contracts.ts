/** 与 backend contract 一一对应的 TS 类型（NDJSON / JSON payloads）。 */

export type ScopeMode = 'all' | 'sessions'

export interface ScopeRequest {
  mode: ScopeMode
  session_ids?: string[] | null
  start_timestamp?: number | null
  end_timestamp?: number | null
  max_results?: number | null
}

export interface SessionDTO {
  session_id: string
  platform: string
  name: string
  chat_type: string
}

export interface ReadinessDTO {
  database: { status: string; session_count: number | null; message_count: number | null; message?: string | null }
  semantic: { status: string } | null
  provider: { status: string; provider?: string | null; model?: string | null }
  web_search?: { available: boolean; provider?: string | null }
}

export interface DigestSummaryDTO {
  run_id: string
  day: string
  status: string
  item_count: number
  group_count: number
  root_message_count: number
  window_start: string
  window_end: string
  sent_at: string | null
  groups: string[]
  preview_titles: string[]
}

export interface DigestSourceDTO {
  id: string
  session_id: string
  group: string
  time: string
  speaker: string
  context_only: boolean
  quote: string
}

export interface DigestTopicItemDTO {
  index: number
  category: string
  category_label: string
  merged?: boolean
  is_priority?: boolean
  title: string
  summary: string
  why_it_matters: string
  action: string
  urls: string[]
  session_ids: string[]
  groups: string[]
  speakers?: string[]
  sources: DigestSourceDTO[]
}

export interface DigestDetailDTO {
  run_id: string
  day: string
  status: string
  sent_at: string | null
  window_start: string
  window_end: string
  group_count: number
  root_message_count: number
  items: DigestTopicItemDTO[]
}

export interface ChatModelProfileDTO {
  id: string
  provider: string
  model: string
  ready: boolean
  error_code: string | null
  message: string | null
  default_reasoning_effort: string | null
  effective_reasoning_effort?: string | null
  supported_reasoning_efforts: string[]
}

export interface ChatModelsResponseDTO {
  status: string
  error: string | null
  active_profile_id: string | null
  active_provider: string | null
  active_model: string | null
  active_reasoning_effort: string | null
  profiles: ChatModelProfileDTO[]
}

export interface ChatModelSelection {
  profileId: string | null
  reasoningEffort: string | null
}

export interface SystemStatusDTO {
  checked_at_ms: number
  today_start_ms: number
  database: {
    status: string
    session_count: number | null
    message_count: number | null
    today_message_count: number | null
    latest_message_timestamp_ms: number | null
  }
  semantic: {
    status: 'missing' | 'building' | 'completed' | 'partial' | 'failed' | 'stale'
    canonical_message_count: number | null
    indexed_message_count: number | null
    lag_messages: number | null
    last_error: string | null
    updated_at?: number | null
  } | null
  provider: {
    status: string
    provider?: string | null
    model?: string | null
  }
  onebot: {
    configured: boolean
    status: 'online' | 'offline' | 'unreachable' | 'unconfigured'
    ws_connections: number
    qr_available: boolean
    inserted?: number
    errors?: number
    backfill_inserted?: number
    last_backfill_at?: number | null
    last_connected_at?: number | null
    last_disconnected_at?: number | null
    error?: string
  }
}

/** 子消息在当前群转发记录中的位置；original_timestamp 与外层转发时间分开。 */
export interface ForwardProvenanceDTO {
  root_message_id: string
  parent_message_id: string
  path: string
  original_timestamp: number | null
  root_source_message_id: string | null
  source_file: string | null
  source_record_index: number | null
}

export interface SourceSnapshot {
  session_display: string
  author_display: string | null
  timestamp_ms: number
  timezone: string
  excerpt: string
  excerpt_truncated: boolean
  // 摘录保留实际原文位置，完整消息由来源查看接口按需读取。
  excerpt_offset?: number
  content_total_chars?: number | null
  source_message_id: string | null
  urls: string[]
  forward?: ForwardProvenanceDTO
  unexpanded_forward_paths?: string[]
  sender_platform_id?: string | null
  sender_uin?: string | null
}

export interface SourceItem {
  index: number
  kind: 'message' | 'web' | 'structured' | 'unavailable'
  evidence_ids: string[]
  relations: string[]
  session_id?: string
  internal_message_id?: string
  snapshot?: SourceSnapshot
  title?: string
  url?: string
  urls?: string[]
  site_name?: string
  excerpt?: string
  fetched_at?: string
  from_cache?: boolean
  locator_kind?: string
  locator?: string
  value?: unknown
  limitations?: string[]
}

export interface ContextMessageDTO {
  internal_message_id: string
  session_id: string
  session_display: string
  sender: string | null
  timestamp: number
  content: string
  is_target: boolean
  forward?: ForwardProvenanceDTO
  timestamp_semantics?: 'forwarded_at'
  original_timestamp_utc?: string | null
  source_message_id?: string | null
  sender_platform_id?: string | null
  sender_uin?: string | null
  unexpanded_forward_paths?: string[]
}

export interface SourceContextResponseDTO {
  source_index?: number
  messages: ContextMessageDTO[]
  outer_before?: ContextMessageDTO[]
  outer_after?: ContextMessageDTO[]
}

export interface SourceMessageContentDTO {
  index: number
  content: string
  truncated: boolean
}

export interface SourceMessagesResponseDTO {
  messages: SourceMessageContentDTO[]
}

export interface FollowUpQuoteRequestDTO {
  text: string
  source_message_ordinal?: number | null
  source_indices?: number[]
}

export interface FollowUpQuote {
  text: string
  sourceMessageOrdinal?: number
  sourceIndices: number[]
}

export interface SourceInspectionTarget {
  turnId: string
  sources: SourceItem[]
  conversationId: string | null
  traceId: string | null
  messageOrdinal?: number
  selectedIndex: number | null
  trigger?: HTMLElement | null
}

export interface ToolResultItem {
  kind: 'message' | 'structured'
  source_handle: string
  sender?: string
  timestamp?: number
  session?: string
  content?: string
  content_truncated?: boolean
  hit?: boolean
  urls?: string[]
  locator_kind?: string
  locator?: string
  value?: unknown
}

export interface ToolResultProjection {
  tool_call_id: string
  tool_name: string
  tool_result_id: string
  status: string
  result: {
    items: ToolResultItem[]
    item_kind: 'messages' | 'structured' | 'none'
    total_items: number
    message_items: number
    structured_items: number
    hit_items: number
    limitations: string[]
    transport_truncated: boolean
    transport_max_items: number
    cumulative_search_hit_messages?: number
  }
}

export interface ProcessStep {
  kind: 'thinking' | 'tool'
  text?: string
  text_truncated?: boolean
  visibility?: string
  tool_call_id?: string
  tool_name?: string
  arguments?: Record<string, unknown> | null
  status?: string
  error_code?: string | null
  duration_ms?: number | null
  result_status?: string | null
  total_items?: number | null
  hit_items?: number | null
  total_hits?: number | null
  retrieved_count?: number | null
  item_kind?: string | null
  limitations?: string[] | null
  retrieval?: Record<string, unknown> | null
}

export interface RetrievalWindowDTO {
  resolved_time_range: Record<string, unknown>
  retrieval_coverage: Record<string, unknown> | null
}

export interface ProcessProjection {
  schema_version: number
  router?: Record<string, unknown> | null
  plan?: Record<string, unknown> | null
  steps: ProcessStep[]
  usage?: Record<string, number> | null
  error?: Record<string, unknown> | null
  status?: string | null
  search_hit_messages?: number | null
}

export interface ConversationSummaryDTO {
  conversation_id: string
  created_at: string
  updated_at: string
  title: string
  message_count: number
  preview: string | null
  scope: ScopeRequest | null
  archived_at?: string | null
}

export interface MessageDTO {
  message_id: string
  ordinal: number
  role: 'user' | 'assistant'
  content: string
  created_at: string
  trace_id: string | null
  process_projection: ProcessProjection | null
  sources?: SourceItem[]
  limitations?: string[]
  answer_blocks?: AnswerBlockDTO[]
  resolved_time_range?: Record<string, unknown> | null
  retrieval_coverage?: Record<string, unknown> | null
  retrieval_windows?: RetrievalWindowDTO[]
}

/** 后端正式内容块与去重来源编号的绑定，不解析正文猜引用。 */
export interface AnswerBlockDTO {
  block_id: string
  text: string
  source_indices: number[]
}

export interface ConversationDTO {
  conversation_id: string
  created_at: string
  updated_at: string
  scope: ScopeRequest | null
  archived_at?: string | null
  messages: MessageDTO[]
}

/** stream.started / stream.end 信封事件。 */
export interface StreamEnvelope {
  type: 'stream.started' | 'stream.end'
  request_id: string
  conversation_id?: string | null
  status?: 'completed' | 'failed' | 'aborted' | 'error'
  trace_id?: string | null
  message_ordinal?: number | null
  conversation_summary?: ConversationSummaryDTO | null
  sources?: SourceItem[]
  limitations?: string[]
  answer_blocks?: AnswerBlockDTO[]
  resolved_time_range?: Record<string, unknown> | null
  retrieval_coverage?: Record<string, unknown> | null
  retrieval_windows?: RetrievalWindowDTO[]
  error_code?: string | null
  error_message?: string | null
}

export interface StreamEvent {
  type: string
  sequence: number
  request_id?: string
  trace_id?: string | null
  content?: string | null
  thinking_visibility?: 'public_summary' | 'provider_reasoning' | null
  route?: string | null
  plan?: Record<string, unknown> | null
  tool_name?: string | null
  tool_call_id?: string | null
  arguments?: Record<string, unknown> | null
  result_summary?: Record<string, unknown> | null
  result_projection?: ToolResultProjection | null
  provisional?: boolean
  error_code?: string | null
  error_message?: string | null
  duration_ms?: number | null
  usage?: Record<string, number> | null
  source_operation?: string | null
  source_sequence?: number | null
  parent_operation_id?: string | null
  metadata?: Record<string, unknown>
}
