/** 管理后台（/api/admin/*）HTTP 客户端。 */

import type {
  AdminAuthStatusDTO,
  AdminConfigResponseDTO,
  AdminDigestStatusDTO,
  AdminEventDTO,
  AdminGroupsResponseDTO,
  AdminImportDiagnosticsDTO,
  AdminMemoryDetailResponseDTO,
  AdminMemoryListResponseDTO,
  AdminNotificationsDTO,
  AdminOverviewDTO,
  AdminTraceDetailDTO,
  AdminTraceSummaryDTO,
  AdminUsageResponseDTO,
  ChatGPTAccountsStatusDTO,
  DigestJobStatusDTO,
  DiscoverModelsRequestDTO,
  DiscoverModelsResponseDTO,
  GroupControlRuleDTO,
  GroupStatsDTO,
  ImportResultDTO,
  MemoryEntryDTO,
  ModelProfileInput,
  SemanticJobMode,
  SemanticJobStatusDTO,
  SyncModelCapabilitiesResponseDTO,
} from '@/types/admin'

async function parseAdminError(response: Response): Promise<string> {
  try {
    const detail = (await response.json())?.detail
    if (typeof detail === 'string') return detail
    if (detail?.message) return String(detail.message)
    if (detail?.error_code) return String(detail.error_code)
  } catch {
    // 非 JSON body 回退到状态文本
  }
  return `${response.status} ${response.statusText}`
}

async function adminRequest<T>(input: string, init?: RequestInit): Promise<T> {
  const response = await fetch(input, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
  if (!response.ok) throw new Error(await parseAdminError(response))
  return (await response.json()) as T
}

export const adminApi = {
  authStatus: () => adminRequest<AdminAuthStatusDTO>('/api/admin/auth/status'),

  login: (password: string) =>
    adminRequest<AdminAuthStatusDTO & { status: string }>('/api/admin/auth/login', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),

  logout: () => adminRequest<{ status: string }>('/api/admin/auth/logout', { method: 'POST' }),

  overview: () => adminRequest<AdminOverviewDTO>('/api/admin/overview'),

  checkWebModel: (target?: string | { profileId?: string; draft?: ModelProfileInput }) => {
    const body = typeof target === 'string'
      ? { profile_id: target }
      : target?.draft
        ? { draft: target.draft }
        : target?.profileId
          ? { profile_id: target.profileId }
          : {}
    return adminRequest<{ model: string }>('/api/admin/models/check', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  },

  discoverModels: (payload: DiscoverModelsRequestDTO) =>
    adminRequest<DiscoverModelsResponseDTO>('/api/admin/models/discover', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  syncModelCapabilities: (revision: string) =>
    adminRequest<SyncModelCapabilitiesResponseDTO>('/api/admin/models/sync', {
      method: 'POST',
      body: JSON.stringify({ revision }),
    }),

  importQce: (file: File) => adminRequest<ImportResultDTO>('/api/admin/imports/qce', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Trivae-Filename': encodeURIComponent(file.name) },
    body: file,
  }),

  rebuildLexical: () => adminRequest<{ indexed: number }>('/api/admin/imports/lexical', { method: 'POST' }),

  importDiagnostics: (limit = 20) =>
    adminRequest<AdminImportDiagnosticsDTO>(`/api/admin/imports/diagnostics?limit=${limit}`),

  getConfig: () => adminRequest<AdminConfigResponseDTO>('/api/admin/config'),

  patchConfig: (patch: Record<string, unknown>) =>
    adminRequest<AdminConfigResponseDTO>('/api/admin/config', {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),

  saveProfile: (profile: ModelProfileInput, edit: boolean, revision: string) =>
    adminRequest<AdminConfigResponseDTO>('/api/admin/models', {
      method: 'POST', body: JSON.stringify({ profile, edit, revision }),
    }),

  deleteProfile: (profileId: string, revision: string) =>
    adminRequest<AdminConfigResponseDTO>(
      `/api/admin/models/${encodeURIComponent(profileId)}?revision=${encodeURIComponent(revision)}`,
      { method: 'DELETE' },
    ),

  chatgptAccounts: () => adminRequest<ChatGPTAccountsStatusDTO>('/api/admin/chatgpt/accounts'),

  selectChatGPTAccount: (accountId: string) =>
    adminRequest<ChatGPTAccountsStatusDTO>('/api/admin/chatgpt/accounts/select', {
      method: 'POST',
      body: JSON.stringify({ account_id: accountId }),
    }),

  loginChatGPTAccount: (payload?: { new_account?: boolean; account_id?: string }) =>
    adminRequest<ChatGPTAccountsStatusDTO>('/api/admin/chatgpt/accounts/login', {
      method: 'POST',
      body: JSON.stringify(payload ?? {}),
    }),

  logoutChatGPTAccount: (accountId?: string) =>
    adminRequest<ChatGPTAccountsStatusDTO>('/api/admin/chatgpt/accounts/logout', {
      method: 'POST',
      body: JSON.stringify(accountId ? { account_id: accountId } : {}),
    }),

  groups: () => adminRequest<AdminGroupsResponseDTO>('/api/admin/groups?include_stats=false'),

  qqGroups: () => adminRequest<AdminGroupsResponseDTO | { error: { message: string } }>('/api/admin/onebot/groups'),

  groupStats: () => adminRequest<Record<string, GroupStatsDTO>>('/api/admin/groups/stats'),

  patchGroup: (groupId: string, patch: Partial<GroupControlRuleDTO>) =>
    adminRequest<{ group_id: string; version: number; rule: GroupControlRuleDTO }>(
      `/api/admin/groups/${encodeURIComponent(groupId)}`,
      { method: 'PATCH', body: JSON.stringify(patch) },
    ),

  triggerBackfill: () =>
    adminRequest<{ status: string; groups_checked: number; inserted: number; duplicate: number; errors: number }>(
      '/api/admin/onebot/backfill',
      { method: 'POST' },
    ),

  semanticStatus: () => adminRequest<SemanticJobStatusDTO>('/api/admin/semantic/update'),

  triggerSemanticUpdate: (mode: SemanticJobMode = 'update') =>
    adminRequest<{ started: boolean; job: SemanticJobStatusDTO }>('/api/admin/semantic/update', {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),

  digestStatus: () => adminRequest<AdminDigestStatusDTO>('/api/admin/digests/status'),

  triggerDigestPreview: (payload?: { date?: string | null; model_id?: string | null }) =>
    adminRequest<{ started: boolean; job: DigestJobStatusDTO }>('/api/admin/digests/preview', {
      method: 'POST',
      body: JSON.stringify(payload ?? {}),
    }),

  triggerDigestRun: (payload?: { delivery_day?: string | null; model_id?: string | null }) =>
    adminRequest<{ started: boolean; job: DigestJobStatusDTO }>('/api/admin/digests/run', {
      method: 'POST',
      body: JSON.stringify(payload ?? {}),
    }),

  resumeDigestRun: (runId: string, payload?: { model_id?: string | null }) =>
    adminRequest<{ started: boolean; job: DigestJobStatusDTO }>(
      `/api/admin/digests/${encodeURIComponent(runId)}/resume`,
      { method: 'POST', body: JSON.stringify(payload ?? {}) },
    ),

  sendDigestRun: (runId: string) =>
    adminRequest<{ started: boolean; job: DigestJobStatusDTO }>(
      `/api/admin/digests/${encodeURIComponent(runId)}/send`,
      { method: 'POST' },
    ),

  dismissDigestRun: (runId: string) =>
    adminRequest<{ status: string; run_id: string }>(
      `/api/admin/digests/${encodeURIComponent(runId)}/dismiss`,
      { method: 'POST' },
    ),

  traceExportUrl: (traceId: string, view: 'transcript' | 'raw' = 'transcript', context: 'delta' | 'full' = 'delta') => {
    const qs = new URLSearchParams({ view })
    if (view === 'transcript' && context !== 'delta') qs.set('context', context)
    return `/api/admin/traces/${encodeURIComponent(traceId)}/export?${qs.toString()}`
  },

  traces: (params?: {
    limit?: number
    offset?: number
    channel?: string
    status?: string
    group_id?: string
    query?: string
  }) => {
    const qs = new URLSearchParams()
    if (params?.limit) qs.set('limit', String(params.limit))
    if (params?.offset) qs.set('offset', String(params.offset))
    if (params?.channel) qs.set('channel', params.channel)
    if (params?.status) qs.set('status', params.status)
    if (params?.group_id) qs.set('group_id', params.group_id)
    if (params?.query?.trim()) qs.set('query', params.query.trim())
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return adminRequest<{ items: AdminTraceSummaryDTO[]; total: number }>(`/api/admin/traces${suffix}`)
  },

  traceDetail: (traceId: string) =>
    adminRequest<AdminTraceDetailDTO>(`/api/admin/traces/${encodeURIComponent(traceId)}`),

  usage: (days = 7) => adminRequest<AdminUsageResponseDTO>(`/api/admin/usage?days=${days}`),

  events: (params?: { limit?: number; category?: string; level?: string }) => {
    const qs = new URLSearchParams()
    if (params?.limit) qs.set('limit', String(params.limit))
    if (params?.category) qs.set('category', params.category)
    if (params?.level) qs.set('level', params.level)
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return adminRequest<{ items: AdminEventDTO[] }>(`/api/admin/events${suffix}`)
  },

  notifications: () => adminRequest<AdminNotificationsDTO>('/api/admin/notifications'),

  sendTestMail: () =>
    adminRequest<{ status: string; recipient: string; message_id: string }>('/api/admin/notifications/test', {
      method: 'POST',
    }),

  memoryEntries: (params?: { session_id?: string; status?: string; kind?: string; query?: string; limit?: number }) => {
    const qs = new URLSearchParams()
    if (params?.session_id) qs.set('session_id', params.session_id)
    if (params?.status) qs.set('status', params.status)
    if (params?.kind) qs.set('kind', params.kind)
    if (params?.query?.trim()) qs.set('query', params.query.trim())
    if (params?.limit) qs.set('limit', String(params.limit))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return adminRequest<AdminMemoryListResponseDTO>(`/api/admin/memory/entries${suffix}`)
  },

  memoryDetail: (entryId: string) =>
    adminRequest<AdminMemoryDetailResponseDTO>(`/api/admin/memory/entries/${encodeURIComponent(entryId)}`),

  expireMemories: () =>
    adminRequest<{ initialized: boolean; expired: number }>('/api/admin/memory/expire', { method: 'POST' }),

  setMemoryStatus: (entryId: string, status: 'active' | 'archived') =>
    adminRequest<{ status: string; entry: MemoryEntryDTO }>(
      `/api/admin/memory/entries/${encodeURIComponent(entryId)}/status`,
      { method: 'POST', body: JSON.stringify({ status }) },
    ),

  rollbackMemoryRevision: (revisionId: number) =>
    adminRequest<{ status: string; entry: MemoryEntryDTO | null }>(
      `/api/admin/memory/revisions/${revisionId}/rollback`,
      { method: 'POST' },
    ),
}
