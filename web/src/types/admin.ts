/** 管理后台（/api/admin/*）TypeScript 契约定义。 */

import type { SystemStatusDTO } from '@/types/contracts'

export type AdminTabId = 'overview' | 'setup' | 'models' | 'groups' | 'memory' | 'traces' | 'logs'
export type GroupReplyMode = 'off' | 'admins_only' | 'allowlist' | 'everyone'
export type DigestPriority = 'priority' | 'normal'

export interface ImportResultDTO {
  session_id: string
  name: string
  received: number
  inserted: number
  duplicates: number
  conflicts: number
  enriched: number
  errors: number
  indexed: number | null
  index_error?: string
}

export interface AdminAuthStatusDTO {
  auth_required: boolean
  authenticated: boolean
  local_only_blocked: boolean
}

export interface ModelControlConfigDTO {
  web_model_id: string | null
  onebot_model_id: string | null
  digest_model_id?: string | null
  max_tool_rounds: number | null
  reasoning_effort: string | null
  api_reasoning_effort?: string | null
  answer_calibration_enabled: boolean | null
}

export interface GroupControlRuleDTO {
  ingest_enabled: boolean | null
  digest_enabled?: boolean | null
  digest_priority?: DigestPriority | null
  reply_mode?: GroupReplyMode | null
  reply_allowlist_user_ids: string[]
  cooldown_seconds: number | null
  daily_limit: number | null
  user_daily_limit: number | null
  model_id: string | null
}

export interface OneBotControlConfigDTO {
  reply_paused: boolean
  admin_user_ids: string[]
  private_reply_enabled: boolean
  private_reply_user_ids: string[] | null
  default_group_cooldown_seconds: number
  default_group_daily_limit: number | null
  default_user_daily_limit: number | null
  groups: Record<string, GroupControlRuleDTO>
}

export interface DigestControlConfigDTO {
  schedule_paused: boolean
  preferences?: string
}

export interface RuntimeControlConfigDTO {
  version: number
  updated_at: string | null
  models: ModelControlConfigDTO
  onebot: OneBotControlConfigDTO
  digest?: DigestControlConfigDTO
}

export interface EffectiveModelDTO {
  status: 'ready' | 'not_configured'
  profile_id?: string | null
  provider?: string
  model?: string
  max_tool_rounds?: number
  reasoning_effort?: string | null
  answer_calibration_enabled?: boolean
  error_code?: string | null
  error?: string
}

export interface ModelProfileInput {
  id: string
  provider: string
  model: string
  base_url: string
  api_key: string
  model_context_window_tokens?: string | number | null
}

export interface DiscoverModelsRequestDTO {
  provider: string
  base_url?: string
  api_key?: string
  profile_id?: string
}

export interface ModelCapabilitiesDTO {
  supported_reasoning_efforts: string[]
  default_reasoning_effort?: string | null
  context_window_tokens?: number | null
}

export interface DiscoverModelsResponseDTO {
  models: string[]
  total: number
  model_capabilities?: Record<string, ModelCapabilitiesDTO>
}

export interface SyncModelCapabilitiesResponseDTO extends AdminConfigResponseDTO {
  sync: {
    synced: string[]
    skipped: string[]
    changed: boolean
  }
}

export interface ModelProfileStatusDTO {
  base_url: string
  id: string
  provider: string
  model: string
  auth_type: string
  auth_env: string | null
  default_reasoning_effort: string | null
  supported_reasoning_efforts: string[]
  model_context_window_tokens?: number | null
  discovered_context_window_tokens?: number | null
  effective_context_window_tokens?: number | null
  is_catalog_default: boolean
  ready: boolean
  error_code: string | null
  message: string | null
}

export interface ChatGPTAccountDTO {
  account_id: string
  email: string
  label: string
  signed_in: boolean
  plan_usage_enabled: boolean
  expires_at: number | null
}

export interface ChatGPTAccountsStatusDTO {
  mode: 'bridge' | 'local'
  bridge_online: boolean | null
  authenticated: boolean
  plan_usage_enabled: boolean
  selected_account: string | null
  active_account: string | null
  auth_generation?: number | null
  accounts: ChatGPTAccountDTO[]
  login_in_progress: boolean
  last_login_error: string | null
  last_login_account_id: string | null
  error: string | null
  error_code: string | null
  warning?: string | null
}

export interface AdminConfigResponseDTO {
  catalog_revision: string | null
  saved_profile_id?: string | null
  config: RuntimeControlConfigDTO
  service_defaults?: {
    answer_calibration_enabled: boolean
    max_tool_rounds: number
  }
  model_profiles: ModelProfileStatusDTO[]
  effective_models: {
    web: EffectiveModelDTO
    onebot: EffectiveModelDTO
    digest?: EffectiveModelDTO
  }
}

export type SemanticJobMode = 'update' | 'rebuild' | 'resume'

export interface SemanticJobStatusDTO {
  running: boolean
  external_running?: boolean
  mode?: SemanticJobMode | null
  last_started_at_ms: number | null
  last_finished_at_ms: number | null
  last_result: Record<string, unknown> | null
  last_error: string | null
}

export interface DigestProgressDTO {
  phase: 'starting' | 'loading' | 'batch' | 'synthesis' | 'finalizing' | 'sending' | string
  completed: number
  total: number
  batch_index?: number
  batch_count?: number
  group?: string | null
  reused_batches?: number
  candidate_count?: number
  message?: string
}

export interface DigestJobStatusDTO {
  running: boolean
  external_running: boolean
  action: 'preview' | 'run' | 'resume' | 'send' | null
  run_id: string | null
  started_at_ms: number | null
  finished_at_ms: number | null
  last_result: Record<string, unknown> | null
  last_error: string | null
  progress?: DigestProgressDTO | null
}

export interface AdminDigestRunDTO {
  run_id: string
  kind: 'formal' | 'preview'
  day: string
  status: string
  created_at: string
  sent_at: string | null
  last_error: string | null
  has_report: boolean
  item_count: number | null
  root_message_count: number | null
  completed_batches?: number | null
  can_resume: boolean
  can_send: boolean
  can_dismiss?: boolean
}

export interface AdminDigestStatusDTO {
  job: DigestJobStatusDTO
  schedule_paused: boolean
  preferences?: string
  effective_model?: EffectiveModelDTO | null
  mail_configured: boolean
  recipient: string | null
  mail_error: string | null
  runs: AdminDigestRunDTO[]
}

export interface ImportErrorDiagnosticDTO {
  error_id: string
  error_code: string
  error_message: string
  source_record_index: number | null
  raw_locator: string | null
}

export interface ImportBatchDiagnosticDTO {
  batch_id: string
  source_file: string
  source_id: string
  session_id: string | null
  started_at: string
  finished_at: string | null
  received_count: number
  inserted_count: number
  duplicate_count: number
  conflict_count: number
  error_count: number
  status: string
  error_message: string | null
  errors: ImportErrorDiagnosticDTO[]
}

export interface AdminImportDiagnosticsDTO {
  total: number
  batches: ImportBatchDiagnosticDTO[]
}

export interface AdminNotificationsDTO {
  mail_configured: boolean
  mail_env_source: string | null
  recipient: string | null
  smtp_host: string | null
  mail_error: string | null
  monitor_state: Record<string, unknown>
}

export interface AdminEventDTO {
  event_id: number
  created_at_ms: number
  level: 'info' | 'warning' | 'error'
  category: string
  message: string
  detail: Record<string, unknown> | null
}

export interface AdminUsageTotalsDTO {
  queries?: number
  errors?: number
  input_tokens?: number
  output_tokens?: number
  cached_tokens?: number
  cache_hit_rate?: number | null
  avg_duration_ms?: number | null
}

export interface AdminOverviewDTO {
  system: SystemStatusDTO
  config: RuntimeControlConfigDTO
  effective_models: {
    web: EffectiveModelDTO
    onebot: EffectiveModelDTO
    digest?: EffectiveModelDTO
  }
  semantic_job: SemanticJobStatusDTO
  digest?: {
    schedule_paused: boolean
    job: DigestJobStatusDTO
    latest_run: AdminDigestRunDTO | null
  }
  web_search?: {
    available: boolean
    provider: string
  }
  notifications: AdminNotificationsDTO
  usage_7d: AdminUsageTotalsDTO
  recent_events: AdminEventDTO[]
}

export interface AdminGroupItemDTO {
  group_id: string
  session_id: string
  name: string
  platform: string
  chat_type: string
  in_qq: boolean | null
  has_session: boolean
  is_custom_rule: boolean
  rule: GroupControlRuleDTO & {
    ingest_enabled: boolean
    digest_enabled: boolean
    digest_priority?: DigestPriority
    reply_mode: GroupReplyMode
  }
  today_reply_count: number
}

export interface GroupStatsDTO {
  message_count: number
  today_message_count: number
  earliest_timestamp_ms: number | null
  latest_timestamp_ms: number | null
  semantic_chunk_count: number
  semantic_latest_timestamp_ms: number | null
}

export interface AdminGroupsResponseDTO {
  onebot: OneBotControlConfigDTO
  groups: AdminGroupItemDTO[]
  startup_defaults: {
    ingest_group_ids: string[] | null
    reply_group_ids: string[]
    private_reply_user_ids: string[]
  }
  today_user_reply_counts: Record<string, number>
}

export interface AdminTraceSummaryDTO {
  trace_id: string
  request_id: string
  channel: 'web' | 'qq_group' | 'qq_private'
  group_id: string | null
  user_id: string | null
  query: string
  scope_session_ids: string[] | null
  started_at: string
  terminal_at: string | null
  terminal_outcome: string
  duration_ms: number | null
  provider: string | null
  model: string | null
  tool_count: number
  error_code: string | null
  input_tokens: number
  output_tokens: number
  cached_tokens: number
  total_tokens: number
  cache_hit_rate: number | null
}

export interface AdminTraceStepDTO {
  sequence: number
  kind: 'route' | 'plan' | 'thinking' | 'tool' | 'retrieval' | 'calibration' | 'error'
  title: string
  text?: string
  tool_name?: string
  arguments?: unknown
  result?: Record<string, unknown> | null
  detail?: Record<string, unknown>
  duration_ms: number | null
  outcome: string | null
}

export interface AdminTraceDetailDTO {
  trace_id: string
  request_id: string
  channel: 'web' | 'qq_group' | 'qq_private'
  group_id: string | null
  user_id: string | null
  query: string
  scope: Record<string, unknown> | null
  started_at: string
  terminal_at: string | null
  terminal_status: string
  terminal_outcome: string
  completeness: string
  duration_ms: number | null
  providers: string[]
  models: string[]
  configuration: Record<string, unknown>
  model_turns: number
  tool_count: number
  retrieval_count: number
  usage: {
    input_tokens: number
    output_tokens: number
    cached_tokens: number
    total_tokens: number
    cache_hit_rate: number | null
  }
  stage_durations_ms: Record<string, number>
  steps: AdminTraceStepDTO[]
  final_answer: string | null
  failures: Array<{
    sequence: number
    operation: string
    error_code: string
    origin_stage: string
    category: string
  }>
  event_count: number
}

export interface AdminUsageBucketDTO {
  queries: number
  errors: number
  input_tokens: number
  output_tokens: number
  cached_tokens?: number
}

export interface AdminUsageResponseDTO {
  days: number
  totals: AdminUsageTotalsDTO
  by_day: Array<AdminUsageBucketDTO & { date: string }>
  by_channel: Array<AdminUsageBucketDTO & { channel: string }>
  by_model: Array<AdminUsageBucketDTO & { model: string }>
  by_group: Array<AdminUsageBucketDTO & { group_id: string }>
  qq_reply_history: Array<{ date: string; scope_type: string; scope_id: string; count: number }>
}

export type MemoryKind = 'dynamic' | 'practice' | 'discussion' | 'glossary' | 'rule'
export type MemoryStatus = 'draft' | 'active' | 'superseded' | 'expired' | 'archived'

export interface MemoryDiscussionSideDTO {
  label: string
  reasons: string[]
}

export interface MemoryDiscussionDTO {
  sides: MemoryDiscussionSideDTO[]
  consensus: string
}

export interface MemoryEntryDTO {
  entry_id: string
  session_id: string
  session_name?: string
  kind: MemoryKind
  title: string
  conclusion: string
  points: string[]
  discussion: MemoryDiscussionDTO | null
  as_of: string
  may_expire: boolean
  ttl_days: number | null
  stale: boolean
  status: MemoryStatus
  superseded_by: string | null
  source_message_ids: string[]
  created_at: string
  updated_at: string
}

export interface MemoryRevisionDTO {
  revision_id: number
  entry_id: string
  session_id: string
  action: string
  summary: string
  created_at: string
}

export interface MemoryDistillRunDTO {
  run_id: string
  session_id: string
  session_name?: string
  scanned_messages: number
  candidate_episodes: number
  processed_episodes: number
  created_count: number
  updated_count: number
  superseded_count: number
  skipped_count: number
  rejected_count: number
  input_tokens: number
  output_tokens: number
  created_at: string
}

export interface AdminMemoryListResponseDTO {
  initialized: boolean
  total: number
  sessions: Array<{ session_id: string; name: string }>
  items: MemoryEntryDTO[]
  recent_runs: MemoryDistillRunDTO[]
}

export interface AdminMemoryDetailResponseDTO {
  entry: MemoryEntryDTO
  revisions: MemoryRevisionDTO[]
}
