// @vitest-environment happy-dom
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AdminConsole from '@/components/admin/AdminConsole.vue'
import { adminApi } from '@/api/admin'
import type { AdminConfigResponseDTO } from '@/types/admin'

vi.mock('@/api/admin', () => ({
  adminApi: {
    authStatus: vi.fn(),
    login: vi.fn(),
    logout: vi.fn(),
    overview: vi.fn(),
    getConfig: vi.fn(),
    patchConfig: vi.fn(),
    groups: vi.fn(),
    qqGroups: vi.fn(),
    groupStats: vi.fn(),
    saveProfile: vi.fn(),
    deleteProfile: vi.fn(),
    checkWebModel: vi.fn(),
    discoverModels: vi.fn(),
    syncModelCapabilities: vi.fn(),
    chatgptAccounts: vi.fn(),
    selectChatGPTAccount: vi.fn(),
    loginChatGPTAccount: vi.fn(),
    logoutChatGPTAccount: vi.fn(),
    importQce: vi.fn(),
    importDiagnostics: vi.fn(),
    patchGroup: vi.fn(),
    triggerBackfill: vi.fn(),
    semanticStatus: vi.fn(),
    triggerSemanticUpdate: vi.fn(),
    traces: vi.fn(),
    traceDetail: vi.fn(),
    traceExportUrl: vi.fn((id: string, view = 'transcript') => `/api/admin/traces/${id}/export?view=${view}`),
    usage: vi.fn(),
    events: vi.fn(),
    notifications: vi.fn(),
    sendTestMail: vi.fn(),
    memoryEntries: vi.fn(),
    memoryDetail: vi.fn(),
    expireMemories: vi.fn(),
    setMemoryStatus: vi.fn(),
    rollbackMemoryRevision: vi.fn(),
  },
}))

const mockOverview = {
  system: {
    checked_at_ms: 1765411200000,
    today_start_ms: 1765382400000,
    database: {
      status: 'ready',
      session_count: 2,
      message_count: 1200,
      today_message_count: 45,
      latest_message_timestamp_ms: 1765411100000,
    },
    semantic: {
      status: 'completed' as const,
      canonical_message_count: 1200,
      indexed_message_count: 1200,
      lag_messages: 0,
      last_error: null,
      updated_at: 1765410600000,
    },
    provider: { status: 'ready', provider: 'deepseek', model: 'deepseek-flash' },
    onebot: {
      configured: true,
      status: 'online' as const,
      ws_connections: 1,
      qr_available: false,
      inserted: 45,
      errors: 0,
      backfill_inserted: 3,
      last_backfill_at: 1765410000000,
    },
  },
  config: {
    version: 2,
    updated_at: '2026-12-11T15:00:00+08:00',
    models: {
      web_model_id: 'gpt-6.2-sol',
      onebot_model_id: 'deepseek-flash',
      digest_model_id: 'deepseek-flash' as string | null,
      max_tool_rounds: 6,
      reasoning_effort: 'medium',
      api_reasoning_effort: null as string | null,
      answer_calibration_enabled: true,
    },
    onebot: {
      reply_paused: false,
      admin_user_ids: ['20001'],
      private_reply_enabled: true,
      private_reply_user_ids: null,
      default_group_cooldown_seconds: 15,
      default_group_daily_limit: 50,
      default_user_daily_limit: 10,
      groups: {},
    },
  },
  effective_models: {
    web: { status: 'ready' as const, profile_id: 'gpt-6.2-sol', provider: 'chatgpt-plan', model: 'gpt-6.2-sol', max_tool_rounds: 6, reasoning_effort: 'medium' as string | null, answer_calibration_enabled: true },
    onebot: { status: 'ready' as const, profile_id: 'deepseek-flash', provider: 'deepseek', model: 'deepseek-flash', max_tool_rounds: 6, reasoning_effort: 'low' as string | null, answer_calibration_enabled: true },
    digest: { status: 'ready' as const, profile_id: 'deepseek-flash', provider: 'deepseek', model: 'deepseek-flash', max_tool_rounds: 6, reasoning_effort: 'low' as string | null, answer_calibration_enabled: true },
  },
  semantic_job: { running: false, last_started_at_ms: null, last_finished_at_ms: null, last_result: null, last_error: null },
  notifications: { mail_configured: true, mail_env_source: '.env.alert', recipient: 'admin@example.com', smtp_host: 'smtp.qq.com', mail_error: null, monitor_state: {} },
  usage_7d: { queries: 18, errors: 1, input_tokens: 45000, output_tokens: 8000, cached_tokens: 22500, cache_hit_rate: 0.5, avg_duration_ms: 4200 },
  recent_events: [{ event_id: 1, created_at_ms: 1765411100000, level: 'info' as const, category: 'onebot', message: 'NapCat 已连接', detail: null }],
}

const mockConfig = {
  catalog_revision: "sample",
  config: mockOverview.config,
  model_profiles: [
    {
      id: 'gpt-6.2-sol',
      provider: 'chatgpt-plan',
      model: 'gpt-6.2-sol',
      auth_type: 'chatgpt_oauth',
      base_url: 'https://api.openai.com/v1',
      auth_env: null,
      default_reasoning_effort: 'medium',
      supported_reasoning_efforts: ['medium', 'high'],
      is_catalog_default: true,
      ready: true,
      error_code: null,
      message: null,
    },
    {
      id: 'deepseek-flash',
      provider: 'deepseek',
      model: 'deepseek-flash',
      auth_type: 'api_key',
      base_url: 'https://api.deepseek.com',
      auth_env: 'DEEPSEEK_API_KEY',
      default_reasoning_effort: null,
      supported_reasoning_efforts: [],
      is_catalog_default: false,
      ready: true,
      error_code: null,
      message: null,
    },
  ],
  effective_models: mockOverview.effective_models,
}

const mockGroups = {
  onebot: mockOverview.config.onebot,
  groups: [
    {
      group_id: '31001',
      session_id: 'qq:31001',
      name: '技术交流群',
      platform: 'qq',
      chat_type: 'group',
      in_qq: null,
      has_session: true,
      message_count: 980,
      today_message_count: 32,
      earliest_timestamp_ms: 1760000000000,
      latest_timestamp_ms: 1765411100000,
      semantic_chunk_count: 140,
      semantic_latest_timestamp_ms: 1765410000000,
      is_custom_rule: true,
      rule: {
        ingest_enabled: true,
        digest_enabled: true,
        reply_mode: 'admins_only' as const,
        reply_allowlist_user_ids: [],
        cooldown_seconds: null,
        daily_limit: null,
        user_daily_limit: null,
        model_id: null,
      },
      today_reply_count: 4,
    },
  ],
  startup_defaults: { ingest_group_ids: ['31001'], reply_group_ids: [], private_reply_user_ids: ['20001'] },
  today_user_reply_counts: { '20001': 4 },
}

describe('AdminConsole', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.replaceState(null, '', '/admin')
    vi.mocked(adminApi.overview).mockResolvedValue(mockOverview)
    vi.mocked(adminApi.getConfig).mockResolvedValue(mockConfig)
    vi.mocked(adminApi.patchConfig).mockResolvedValue(mockConfig)
    vi.mocked(adminApi.chatgptAccounts).mockResolvedValue({
      mode: 'bridge',
      bridge_online: true,
      authenticated: true,
      plan_usage_enabled: true,
      selected_account: 'acct-alpha',
      active_account: 'acct-alpha',
      accounts: [
        {
          account_id: 'acct-alpha',
          email: 'alpha@example.com',
          label: 'alpha@example.com (acct-alpha)',
          signed_in: true,
          plan_usage_enabled: true,
          expires_at: 2000000000,
        },
        {
          account_id: 'acct-beta',
          email: 'beta@example.com',
          label: 'beta@example.com (acct-beta)',
          signed_in: true,
          plan_usage_enabled: true,
          expires_at: 2000000000,
        },
      ],
      login_in_progress: false,
      last_login_error: null,
      last_login_account_id: null,
      error: null,
      error_code: null,
    })
    vi.mocked(adminApi.groups).mockResolvedValue(structuredClone(mockGroups))
    vi.mocked(adminApi.groupStats).mockResolvedValue({})
    vi.mocked(adminApi.qqGroups).mockResolvedValue({ error: { message: 'QQ 暂时离线' } })
    vi.mocked(adminApi.patchGroup).mockImplementation(async (groupId, patch) => ({
      group_id: groupId,
      version: 3,
      rule: { ...mockGroups.groups[0]!.rule, ...patch },
    }))
    vi.mocked(adminApi.traces).mockResolvedValue({
      total: 1,
      items: [
        {
          trace_id: 'trace-demo-1',
          request_id: 'onebot-group:31001:20001:a1b2c3d4',
          channel: 'qq_group',
          group_id: '31001',
          user_id: '20001',
          query: '群里今天讨论了什么技术话题？',
          scope_session_ids: ['qq:31001'],
          started_at: '2026-12-11T15:10:00+08:00',
          terminal_at: '2026-12-11T15:10:03+08:00',
          terminal_outcome: 'ok',
          duration_ms: 3000,
          provider: 'deepseek',
          model: 'deepseek-flash',
          tool_count: 2,
          error_code: null,
          input_tokens: 1200,
          output_tokens: 300,
          cached_tokens: 600,
          total_tokens: 1500,
          cache_hit_rate: 0.5,
        },
      ],
    })
    vi.mocked(adminApi.traceDetail).mockResolvedValue({
      trace_id: 'trace-demo-1',
      request_id: 'onebot-group:31001:20001:a1b2c3d4',
      channel: 'qq_group',
      group_id: '31001',
      user_id: '20001',
      query: '群里今天讨论了什么技术话题？',
      scope: { allowed_session_ids: ['qq:31001'] },
      started_at: '2026-12-11T15:10:00+08:00',
      terminal_at: '2026-12-11T15:10:03+08:00',
      terminal_status: 'completed',
      terminal_outcome: 'ok',
      completeness: 'complete',
      duration_ms: 3000,
      providers: ['deepseek'],
      models: ['deepseek-flash'],
      configuration: {},
      model_turns: 2,
      tool_count: 1,
      retrieval_count: 1,
      usage: { input_tokens: 1200, output_tokens: 300, cached_tokens: 600, total_tokens: 1500, cache_hit_rate: 0.5 },
      stage_durations_ms: { runtime: 2800 },
      steps: [
        { sequence: 3, kind: 'thinking', title: '模型思考', text: '先按时间范围检索今日技术关键词', duration_ms: 400, outcome: 'ok' },
        { sequence: 4, kind: 'tool', title: '调用工具：lexical_search', tool_name: 'lexical_search', arguments: { query: '技术' }, result: { returned_messages: 5 }, duration_ms: 85, outcome: 'ok' },
      ],
      final_answer: '今天群里主要讨论了 SQLite WAL 锁优化。',
      failures: [],
      event_count: 8,
    })
    vi.mocked(adminApi.usage).mockResolvedValue({
      days: 7,
      totals: mockOverview.usage_7d,
      by_day: [{ date: '2026-12-11', queries: 18, errors: 1, input_tokens: 45000, output_tokens: 8000, cached_tokens: 22500 }],
      by_channel: [{ channel: 'qq_group', queries: 10, errors: 0, input_tokens: 20000, output_tokens: 4000 }],
      by_model: [{ model: 'deepseek-flash', queries: 10, errors: 0, input_tokens: 20000, output_tokens: 4000, cached_tokens: 12000 }],
      by_group: [{ group_id: '31001', queries: 10, errors: 0, input_tokens: 20000, output_tokens: 4000 }],
      qq_reply_history: [],
    })
    vi.mocked(adminApi.events).mockResolvedValue({ items: mockOverview.recent_events })
  })

  it('requires password login when auth_required is true and unlocks on success', async () => {
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: true, authenticated: false, local_only_blocked: false })
    vi.mocked(adminApi.login).mockResolvedValue({ status: 'ok', auth_required: true, authenticated: true, local_only_blocked: false })

    const wrapper = mount(AdminConsole)
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-login-gate"]').exists()).toBe(true)

    await wrapper.find('[data-testid="admin-password-input"]').setValue('secret123')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(adminApi.login).toHaveBeenCalledWith('secret123')
    expect(wrapper.find('[data-testid="admin-tab-overview"]').exists()).toBe(true)
  })

  it('clears stale authenticated state when logout invalidates local proxy session, and shows error on logout failure', async () => {
    vi.mocked(adminApi.authStatus)
      .mockResolvedValueOnce({ auth_required: true, authenticated: true, local_only_blocked: false })
      .mockRejectedValueOnce(new Error('当前浏览器尚未授权，请先打开本机「Trivae 云端」完成一次绑定。'))
    vi.mocked(adminApi.logout)
      .mockRejectedValueOnce(new Error('注销本机授权会话失败，请稍后重试。'))
      .mockResolvedValueOnce({ status: 'ok' })

    const wrapper = mount(AdminConsole)
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-tab-overview"]').exists()).toBe(true)

    await wrapper.find('.admin-sidebar-foot button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="admin-logout-error"]').text()).toContain('注销本机授权会话失败')
    expect(wrapper.find('[data-testid="admin-tab-overview"]').exists()).toBe(true)

    await wrapper.find('.admin-sidebar-foot button').trigger('click')
    await flushPromises()

    expect(adminApi.logout).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="admin-tab-overview"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('当前浏览器尚未授权')
    wrapper.unmount()
  })

  it('only uploads the selected sample on confirmation and opens its own scope', async () => {
    window.history.replaceState(null, '', '/admin?tab=setup')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    vi.mocked(adminApi.importQce).mockResolvedValue({
      session_id: 'qq:demo-reading', name: '示例读书会', received: 2, inserted: 1,
      errors: 0, conflicts: 0, duplicates: 1, enriched: 0, indexed: 2,
    })
    const wrapper = mount(AdminConsole)
    await flushPromises()
    await wrapper.get('.example').trigger('click')
    expect(adminApi.importQce).not.toHaveBeenCalled()
    await wrapper.get('.import-sheet .primary').trigger('click')
    await flushPromises()
    expect(adminApi.importQce).toHaveBeenCalledOnce()
    expect(wrapper.text()).toContain('重复 1 条')
    await wrapper.get('.import-sheet .primary').trigger('click')
    expect(wrapper.emitted('exit')).toEqual([['qq:demo-reading']])
    wrapper.unmount()
  })

  it('navigates across models, groups, traces, and logs tabs and persists group rule changes', async () => {
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })

    const wrapper = mount(AdminConsole, { attachTo: document.body })
    await flushPromises()
    expect(wrapper.text()).toContain('NapCat 实时采集')

    // 切到模型页并修改数字输入（验证 Vue number 绑定不触发 .trim 报错）后保存
    await wrapper.find('[data-testid="admin-nav-models"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="admin-web-model-select"]').setValue('deepseek-flash')
    await wrapper.find('[data-testid="admin-max-tool-rounds"]').setValue(5)
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(adminApi.patchConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        models: expect.objectContaining({ web_model_id: 'deepseek-flash', max_tool_rounds: 5 }),
      }),
    )

    // 切到群聊权限页：高频开关与回复模式拨动即保存，详情表单单独保存
    await wrapper.find('[data-testid="admin-nav-groups"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('技术交流群')
    await wrapper.find('[data-testid="admin-digest-priority-31001"]').trigger('click')
    await flushPromises()
    expect(adminApi.patchGroup).toHaveBeenCalledWith('31001', { digest_priority: 'priority' })
    await wrapper.find('[data-testid="admin-digest-31001"]').setValue(false)
    await flushPromises()
    expect(adminApi.patchGroup).toHaveBeenCalledWith('31001', { digest_enabled: false })
    await wrapper.find('[data-testid="admin-group-reply-mode-31001"]').setValue('everyone')
    await flushPromises()
    expect(adminApi.patchGroup).toHaveBeenCalledWith('31001', { reply_mode: 'everyone' })
    await wrapper.find('[data-testid="admin-group-settings-31001"]').trigger('click')
    expect(wrapper.get('[data-testid="admin-group-model-31001"]').text()).toContain('继承 QQ 默认（deepseek-flash）')
    await wrapper.find('[data-testid="admin-group-model-31001"]').setValue('gpt-6.2-sol')
    await wrapper.find('[data-testid="admin-group-save-31001"]').trigger('click')
    await flushPromises()
    expect(adminApi.patchGroup).toHaveBeenCalledWith('31001', { model_id: 'gpt-6.2-sol' })

    // 切到思考与工具监控页，自动加载首条 Trace 的思考与工具调用详情
    await wrapper.find('[data-testid="admin-nav-traces"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('先按时间范围检索今日技术关键词')
    expect(wrapper.text()).toContain('调用工具：lexical_search')
    expect(wrapper.text()).toContain('SQLite WAL 锁优化')

    // 切到用量与日志页
    await wrapper.find('[data-testid="admin-nav-logs"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('NapCat 已连接')
  })

  it('displays truthful semantic sync status and external timer last_error', async () => {
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })

    // 1. completed 状态必须显示「已同步」与「索引更新」，而不是「未建立」或「最近入库」
    const syncedWrapper = mount(AdminConsole)
    await flushPromises()
    expect(syncedWrapper.text()).toContain('已同步')
    expect(syncedWrapper.text()).toContain('索引更新')
    expect(syncedWrapper.text()).toContain('最近入库')

    // 2. 外部定时任务失败写入 semantic.last_error 时，总览页必须显式暴露失败状态与报错文本
    vi.mocked(adminApi.overview).mockResolvedValueOnce({
      ...mockOverview,
      system: {
        ...mockOverview.system,
        semantic: {
          status: 'stale',
          canonical_message_count: 1500,
          indexed_message_count: 1200,
          lag_messages: 300,
          last_error: 'SemanticIndexStale: canonical messages changed during semantic incremental update',
          updated_at: 1765410600000,
        },
      },
    })
    const errWrapper = mount(AdminConsole)
    await flushPromises()
    expect(errWrapper.text()).toContain('滞后 300')
    expect(errWrapper.text()).toContain('上次更新失败')
    expect(errWrapper.text()).toContain('canonical messages changed during semantic incremental update')

    // 3. 外部全量构建中（status=building，哪怕同时存在实时消息滞后）不可误标为「最近同步于」或「索引更新」
    vi.mocked(adminApi.overview).mockResolvedValueOnce({
      ...mockOverview,
      system: {
        ...mockOverview.system,
        semantic: {
          status: 'building',
          canonical_message_count: 1500,
          indexed_message_count: 1000,
          lag_messages: 500,
          last_error: null,
          updated_at: 1765410600000,
        },
      },
    })
    const buildingWrapper = mount(AdminConsole)
    await flushPromises()
    expect(buildingWrapper.text()).toContain('构建中')
    expect(buildingWrapper.text()).toContain('构建进度更新')
    expect(buildingWrapper.text()).toContain('外部构建执行中（最近进度')
    expect(buildingWrapper.text()).not.toContain('最近同步于')
    expect(buildingWrapper.text()).not.toContain('索引更新')
    expect((buildingWrapper.get('[data-testid="admin-trigger-semantic"]').element as HTMLButtonElement).disabled).toBe(true)
    expect((buildingWrapper.get('[data-testid="admin-trigger-semantic-rebuild"]').element as HTMLButtonElement).disabled).toBe(true)
  })
  it('shows the directory before stats or model setup, auto-saves quick toggles with rollback on error, and distinguishes standby digest', async () => {
    window.history.replaceState(null, '', '/admin?tab=groups')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    vi.mocked(adminApi.groupStats).mockReturnValueOnce(new Promise(() => {}))
    vi.mocked(adminApi.getConfig).mockReturnValueOnce(new Promise(() => {}))
    let resolveLive!: (payload: Awaited<ReturnType<typeof adminApi.qqGroups>>) => void
    vi.mocked(adminApi.qqGroups).mockReturnValueOnce(new Promise(resolve => { resolveLive = resolve }))
    vi.mocked(adminApi.patchGroup).mockImplementation(async (groupId, patch) => ({
      group_id: groupId,
      version: 4,
      rule: { ...mockGroups.groups[0]!.rule, ...patch },
    }))
    const wrapper = mount(AdminConsole, { attachTo: document.body })
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-group-row-31001"]').exists()).toBe(true)
    const dormantGroup = {
      ...structuredClone(mockGroups.groups[0]!),
      group_id: '222',
      session_id: 'qq:222',
      name: '未入库群',
      in_qq: true,
      has_session: false,
      is_custom_rule: false,
      rule: {
        ...mockGroups.groups[0]!.rule,
        ingest_enabled: false,
        digest_enabled: true,
        reply_mode: 'off' as const,
      },
    }
    resolveLive({ ...structuredClone(mockGroups), groups: [dormantGroup, structuredClone(mockGroups.groups[0]!)] })
    await flushPromises()

    // 活跃群自动置顶；未采集且无记录的群日报显示“待机”，且不计入“有效日报”筛选数
    const rows = wrapper.findAll('[data-testid^="admin-group-row-"]')
    expect(rows[0]!.attributes('data-testid')).toBe('admin-group-row-31001')
    expect(wrapper.get('[data-testid="admin-group-row-222"]').text()).toContain('待机')
    expect(wrapper.get('[data-testid="admin-digest-222"]').classes()).toContain('is-dormant')
    const digestFilterBtn = wrapper.findAll('.admin-groups-filters button').find(btn => btn.text().includes('有效日报'))
    expect(digestFilterBtn?.text()).toContain('1')

    // 切到“指定成员”不立即激活旧白名单，而是进入详情草稿，填写后点击保存原子提交
    await wrapper.get('[data-testid="admin-group-reply-mode-222"]').setValue('allowlist')
    await flushPromises()
    expect(adminApi.patchGroup).not.toHaveBeenCalledWith('222', expect.anything())
    expect(wrapper.find('[data-testid="admin-group-allowlist-222"]').exists()).toBe(true)
    await wrapper.get('[data-testid="admin-group-allowlist-222"]').setValue('99001')

    // 搜索零匹配后清空，不销毁行实例，草稿与脏状态完整保留
    await wrapper.get('.admin-search-input').setValue('不存在的群名')
    await flushPromises()
    await wrapper.get('.admin-search-input').setValue('')
    await flushPromises()
    expect((wrapper.get('[data-testid="admin-group-allowlist-222"]').element as HTMLInputElement).value).toBe('99001')
    expect((wrapper.get('[data-testid="admin-group-save-222"]').element as HTMLButtonElement).disabled).toBe(false)

    // 详情保存期间禁用回复模式下拉框，避免在途 allowlist 保存被旧值竞态吞掉
    let resolveAllowlistSave!: (value: Awaited<ReturnType<typeof adminApi.patchGroup>>) => void
    vi.mocked(adminApi.patchGroup).mockImplementationOnce(
      () => new Promise(resolve => { resolveAllowlistSave = resolve }),
    )
    await wrapper.get('[data-testid="admin-group-save-222"]').trigger('click')
    expect((wrapper.get('[data-testid="admin-group-reply-mode-222"]').element as HTMLSelectElement).disabled).toBe(true)
    resolveAllowlistSave({
      group_id: '222',
      version: 4,
      rule: { ...dormantGroup.rule, reply_mode: 'allowlist', reply_allowlist_user_ids: ['99001'] },
    })
    await flushPromises()
    expect((wrapper.get('[data-testid="admin-group-reply-mode-222"]').element as HTMLSelectElement).disabled).toBe(false)
    expect(adminApi.patchGroup).toHaveBeenCalledWith('222', {
      reply_mode: 'allowlist',
      reply_allowlist_user_ids: ['99001'],
    })

    // 已启用指定成员的群编辑名单后切离该模式，自动清理隐藏的名单草稿，保留其他详情修改
    await wrapper.get('[data-testid="admin-group-allowlist-222"]').setValue('88001')
    const group222Cooldown = wrapper.get('[data-testid="admin-group-row-222"] input[type="number"]')
    await group222Cooldown.setValue('20')
    await wrapper.get('[data-testid="admin-group-reply-mode-222"]').setValue('off')
    await flushPromises()
    expect(adminApi.patchGroup).toHaveBeenCalledWith('222', { reply_mode: 'off' })
    await wrapper.get('[data-testid="admin-group-save-222"]').trigger('click')
    await flushPromises()
    expect(adminApi.patchGroup).toHaveBeenLastCalledWith('222', { cooldown_seconds: 20 })

    // 快捷开关与详情保存严格串行，避免慢响应覆盖最新配置
    await wrapper.get('[data-testid="admin-group-settings-31001"]').trigger('click')
    const cooldownInput = wrapper.get('[data-testid="admin-group-row-31001"] input[type="number"]')
    await cooldownInput.setValue('30')
    let resolveFirst!: (value: Awaited<ReturnType<typeof adminApi.patchGroup>>) => void
    const calls: Array<{ groupId: string; patch: Record<string, unknown> }> = []
    vi.mocked(adminApi.patchGroup).mockImplementation((groupId, patch) => {
      calls.push({ groupId, patch: patch as Record<string, unknown> })
      if (calls.length === 1) {
        return new Promise(resolve => { resolveFirst = resolve })
      }
      return Promise.resolve({
        group_id: groupId,
        version: 6,
        rule: { ...mockGroups.groups[0]!.rule, ingest_enabled: false, cooldown_seconds: 30 },
      })
    })
    await wrapper.get('[data-testid="admin-ingest-31001"]').setValue(false)
    await wrapper.get('[data-testid="admin-group-save-31001"]').trigger('click')
    await flushPromises()
    // 第二个请求必须等待第一个请求完成，不会并发发出
    expect(calls).toHaveLength(1)
    expect(calls[0]).toEqual({ groupId: '31001', patch: { ingest_enabled: false } })
    resolveFirst({
      group_id: '31001',
      version: 5,
      rule: { ...mockGroups.groups[0]!.rule, ingest_enabled: false },
    })
    await flushPromises()
    expect(calls).toHaveLength(2)
    expect(calls[1]).toEqual({ groupId: '31001', patch: { cooldown_seconds: 30 } })
    expect((cooldownInput.element as HTMLInputElement).value).toBe('30')

    // 连续两次快捷操作，第一次失败、第二次成功时，第一次的报错不得被第二次成功吞掉
    vi.mocked(adminApi.patchGroup)
      .mockRejectedValueOnce(new Error('采集保存失败'))
      .mockResolvedValueOnce({
        group_id: '31001',
        version: 7,
        rule: { ...mockGroups.groups[0]!.rule, ingest_enabled: false, digest_enabled: false, cooldown_seconds: 30 },
      })
    await wrapper.get('[data-testid="admin-ingest-31001"]').setValue(true)
    await flushPromises()
    await wrapper.get('[data-testid="admin-digest-31001"]').setValue(false)
    await flushPromises()
    expect((wrapper.get('[data-testid="admin-ingest-31001"]').element as HTMLInputElement).checked).toBe(false)
    expect(wrapper.get('[data-testid="admin-group-row-31001"]').text()).toContain('采集保存失败')
    expect(adminApi.groups).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('does not offer missing credentials in channel choices and respects navigation history', async () => {
    window.history.replaceState(null, '', '/admin?tab=models')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    const res = structuredClone(mockConfig)
    res.model_profiles[0]!.ready = false
    vi.mocked(adminApi.getConfig).mockResolvedValueOnce(res)
    const wrapper = mount(AdminConsole)
    await flushPromises()
    expect(wrapper.get('[data-testid="admin-web-model-select"]').text()).not.toContain('gpt-6.2-sol')
    expect(wrapper.get('[data-testid="admin-onebot-model-select"]').text()).toContain('deepseek-flash')
    window.history.replaceState(null, '', '/admin?tab=groups')
    window.dispatchEvent(new PopStateEvent('popstate'))
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-tab-groups"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('QQ 暂时离线')
    wrapper.unmount()
  })

  it('clears previous trace details after applying an empty filter', async () => {
    window.history.replaceState(null, '', '/admin?tab=traces')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    const wrapper = mount(AdminConsole)
    await flushPromises()
    expect(wrapper.get('[data-testid="admin-trace-detail"]').text()).toContain('SQLite WAL')
    vi.mocked(adminApi.traces).mockResolvedValueOnce({ total: 0, items: [] })
    await wrapper.get('[data-testid="admin-trace-channel-filter"]').setValue('web')
    await flushPromises()
    expect(wrapper.get('[data-testid="admin-trace-detail"]').text()).not.toContain('SQLite WAL')
    wrapper.unmount()
  })

  it('isolates API and ChatGPT reasoning effort selectors in mixed-channel model settings', async () => {
    window.history.replaceState(null, '', '/admin?tab=models')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    const res = structuredClone(mockConfig)
    res.model_profiles[1]!.default_reasoning_effort = 'low'
    res.model_profiles[1]!.supported_reasoning_efforts = ['low', 'high', 'max']
    res.config.models.reasoning_effort = 'medium'
    res.config.models.api_reasoning_effort = null
    vi.mocked(adminApi.getConfig).mockResolvedValueOnce(res)

    const wrapper = mount(AdminConsole)
    await flushPromises()
    expect(wrapper.text()).not.toContain('使用模型默认值')
    expect(wrapper.text()).not.toContain('使用服务默认值')
    expect(wrapper.get('[data-testid="admin-effective-summary"]').text()).toContain('gpt-6.2-sol')
    expect(wrapper.get('[data-testid="admin-effective-summary"]').text()).toContain('deepseek-flash')
    const apiSelect = wrapper.get('[data-testid="admin-api-reasoning-effort"]')
    const chatgptSelect = wrapper.get('[data-testid="admin-chatgpt-reasoning-effort"]')
    expect(apiSelect.text()).toContain('跟随模型默认（low）')
    expect(apiSelect.text()).toContain('max')
    expect(chatgptSelect.text()).not.toContain('max')
    expect(wrapper.get('[data-testid="admin-calibration-select"]').text()).toContain('关闭（默认）')

    // 未触碰推理强度而仅改工具轮数时，不得将环境继承的 high 冻结写入 models.yaml。
    res.effective_models.onebot.reasoning_effort = 'high'
    vi.mocked(adminApi.getConfig).mockResolvedValueOnce(res)
    const untouched = mount(AdminConsole)
    await flushPromises()
    await untouched.find('[data-testid="admin-max-tool-rounds"]').setValue(4)
    await untouched.find('form').trigger('submit')
    await flushPromises()
    expect(adminApi.patchConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        models: expect.objectContaining({
          max_tool_rounds: 4,
          api_reasoning_effort: null,
        }),
      }),
    )
    untouched.unmount()

    // 显式选择 low 时才写入覆盖，以覆盖环境中的 TRIVAE_REASONING_EFFORT=high。
    vi.mocked(adminApi.patchConfig).mockClear()
    await apiSelect.setValue('low')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(adminApi.patchConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        models: expect.objectContaining({
          reasoning_effort: 'medium',
          api_reasoning_effort: 'low',
        }),
      }),
    )
    wrapper.unmount()
  })

  it('navigates to long-term memory tab, inspects detail, expires stale entries, and rolls back revision', async () => {
    const sampleEntry = {
      entry_id: 'mem_demo_1',
      session_id: 'qq:31001',
      session_name: '测试研发群',
      kind: 'dynamic' as const,
      title: 'GLM5.4 实测体验',
      conclusion: '思考耗时偏长且指令遵循有波动。',
      points: ['实测思考时间长', '参考图配色未遵守'],
      discussion: null,
      as_of: '2026-12-03',
      may_expire: true,
      ttl_days: 21,
      stale: false,
      status: 'active' as const,
      superseded_by: null,
      source_message_ids: ['qq:31001:1', 'qq:31001:2'],
      created_at: '2026-12-15T10:00:00+08:00',
      updated_at: '2026-12-15T10:00:00+08:00',
    }
    vi.mocked(adminApi.memoryEntries).mockResolvedValue({
      initialized: true,
      total: 1,
      sessions: [{ session_id: 'qq:31001', name: '测试研发群' }],
      items: [sampleEntry],
      recent_runs: [],
    })
    vi.mocked(adminApi.memoryDetail).mockResolvedValue({
      entry: sampleEntry,
      revisions: [
        {
          revision_id: 7,
          entry_id: 'mem_demo_1',
          session_id: 'qq:31001',
          action: 'create',
          summary: '新增实测卡片',
          created_at: '2026-12-15T10:00:00+08:00',
        },
      ],
    })
    vi.mocked(adminApi.expireMemories).mockResolvedValue({ initialized: true, expired: 1 })
    vi.mocked(adminApi.rollbackMemoryRevision).mockResolvedValue({
      status: 'rolled_back',
      entry: { ...sampleEntry, status: 'archived' },
    })

    const wrapper = mount(AdminConsole)
    await flushPromises()
    await wrapper.get('[data-testid="admin-nav-memory"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="admin-tab-memory"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="admin-memory-detail"]').text()).toContain('GLM5.4 实测体验')

    await wrapper.get('[data-testid="admin-memory-expire-btn"]').trigger('click')
    await flushPromises()
    expect(adminApi.expireMemories).toHaveBeenCalledTimes(1)

    expect(wrapper.get('[data-testid="admin-memory-rollback-7"]').trigger('click')).toBeTruthy()
    await flushPromises()
    expect(adminApi.rollbackMemoryRevision).toHaveBeenCalledWith(7)
    wrapper.unmount()
  })

  it('configures digest model separately and switches/logs in ChatGPT accounts from Web UI', async () => {
    window.history.replaceState(null, '', '/admin?tab=models')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    vi.mocked(adminApi.selectChatGPTAccount).mockResolvedValue({
      mode: 'bridge',
      bridge_online: true,
      authenticated: true,
      plan_usage_enabled: true,
      selected_account: 'acct-beta',
      active_account: 'acct-beta',
      accounts: [
        {
          account_id: 'acct-alpha',
          email: 'alpha@example.com',
          label: 'alpha@example.com (acct-alpha)',
          signed_in: true,
          plan_usage_enabled: true,
          expires_at: 2000000000,
        },
        {
          account_id: 'acct-beta',
          email: 'beta@example.com',
          label: 'beta@example.com (acct-beta)',
          signed_in: true,
          plan_usage_enabled: true,
          expires_at: 2000000000,
        },
      ],
      login_in_progress: false,
      last_login_error: null,
      last_login_account_id: null,
      error: null,
      error_code: null,
    })
    vi.mocked(adminApi.loginChatGPTAccount).mockResolvedValue({
      mode: 'bridge',
      bridge_online: true,
      authenticated: true,
      plan_usage_enabled: true,
      selected_account: 'acct-beta',
      active_account: 'acct-beta',
      accounts: [],
      login_in_progress: true,
      last_login_error: null,
      last_login_account_id: null,
      error: null,
      error_code: null,
    })

    const wrapper = mount(AdminConsole)
    await flushPromises()

    // 1. 先编辑每日日报模型与 ChatGPT 推理强度但暂不保存，验证切号、暂时退出再恢复时均不覆盖草稿且保留原始 revision（防绕过 409）
    expect(wrapper.get('[data-testid="admin-effective-summary"]').text()).toContain('当前每日日报')
    await wrapper.get('[data-testid="admin-digest-model-select"]').setValue('gpt-6.2-sol')
    await wrapper.get('[data-testid="admin-chatgpt-reasoning-effort"]').setValue('high')

    // 2. 退出账号导致 gpt-6.2-sol 暂时 ready=false，再切号恢复 ready=true，同时模拟另一标签页把 catalog_revision 改成了 rev-other-tab
    const loggedOutConfig = structuredClone(mockConfig)
    loggedOutConfig.catalog_revision = 'rev-other-tab'
    loggedOutConfig.model_profiles[0]!.ready = false
    const recoveredConfig = structuredClone(mockConfig)
    recoveredConfig.catalog_revision = 'rev-other-tab'
    vi.mocked(adminApi.logoutChatGPTAccount).mockResolvedValueOnce({
      mode: 'bridge',
      bridge_online: true,
      authenticated: false,
      plan_usage_enabled: false,
      selected_account: 'acct-alpha',
      active_account: 'acct-alpha',
      accounts: [
        {
          account_id: 'acct-alpha',
          email: 'alpha@example.com',
          label: 'alpha@example.com (acct-alpha)',
          signed_in: false,
          plan_usage_enabled: false,
          expires_at: 0,
        },
        {
          account_id: 'acct-beta',
          email: 'beta@example.com',
          label: 'beta@example.com (acct-beta)',
          signed_in: true,
          plan_usage_enabled: true,
          expires_at: 2000000000,
        },
      ],
      login_in_progress: false,
      last_login_error: null,
      last_login_account_id: null,
      error: null,
      error_code: null,
    })
    vi.mocked(adminApi.getConfig)
      .mockResolvedValueOnce(loggedOutConfig)
      .mockResolvedValueOnce(recoveredConfig)

    await wrapper.get('[data-testid="admin-chatgpt-logout-acct-alpha"]').trigger('click')
    await flushPromises()
    // 暂时退出后，推理强度草稿仍保持为 high，不被重置为默认值
    expect((wrapper.get('[data-testid="admin-chatgpt-reasoning-effort"]').element as HTMLSelectElement).value).toBe('high')

    // 切换到已授权账号 acct-beta，未保存的日报草稿和推理强度 high 必须全部保留，且提交时仍携带原始 revision "sample"（不绕过 409 冲突检查）
    expect(wrapper.get('[data-testid="admin-chatgpt-accounts-card"]').text()).toContain('alpha@example.com')
    expect(wrapper.get('[data-testid="admin-chatgpt-accounts-card"]').text()).toContain('beta@example.com')
    await wrapper.get('[data-testid="admin-chatgpt-select-acct-beta"]').trigger('click')
    await flushPromises()
    expect(adminApi.selectChatGPTAccount).toHaveBeenCalledWith('acct-beta')
    expect(wrapper.get('[data-testid="admin-chatgpt-account-acct-beta"]').text()).toContain('当前使用中')
    expect((wrapper.get('[data-testid="admin-digest-model-select"]').element as HTMLSelectElement).value).toBe('gpt-6.2-sol')
    expect((wrapper.get('[data-testid="admin-chatgpt-reasoning-effort"]').element as HTMLSelectElement).value).toBe('high')

    // 提交保存模型设置：必须携带初始 revision "sample" 和草稿推理强度 "high"
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(adminApi.patchConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        revision: 'sample',
        models: expect.objectContaining({
          web_model_id: 'gpt-6.2-sol',
          digest_model_id: 'gpt-6.2-sol',
          reasoning_effort: 'high',
        }),
      }),
    )

    // 3. 点击登录新账号后轮询遇到桥接离线：必须报错，绝不可误报为授权成功
    vi.useFakeTimers()
    try {
      await wrapper.get('[data-testid="admin-chatgpt-login-new"]').trigger('click')
      await flushPromises()
      expect(adminApi.loginChatGPTAccount).toHaveBeenCalledWith({ new_account: true })
      expect(wrapper.find('[data-testid="admin-chatgpt-login-pending"]').exists()).toBe(true)

      vi.mocked(adminApi.chatgptAccounts).mockResolvedValueOnce({
        mode: 'bridge',
        bridge_online: false,
        authenticated: false,
        plan_usage_enabled: false,
        selected_account: null,
        active_account: null,
        accounts: [],
        login_in_progress: false,
        last_login_error: null,
        last_login_account_id: null,
        error: '本机 ChatGPT 桥接离线',
        error_code: 'CHATGPT_BRIDGE_OFFLINE',
      })
      await vi.advanceTimersByTimeAsync(2000)
      await flushPromises()
      const cardText = wrapper.get('[data-testid="admin-chatgpt-accounts-card"]').text()
      expect(cardText).toContain('本机 ChatGPT 桥接离线')
      expect(cardText).not.toContain('登录完成')
    } finally {
      vi.useRealTimers()
    }

    wrapper.unmount()
  })

  it('supports semantic rebuild/resume, digest schedule toggle, per-model check/delete, trace export, and import diagnostics', async () => {
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    vi.mocked(adminApi.overview).mockResolvedValue({
      ...mockOverview,
      system: {
        ...mockOverview.system,
        semantic: {
          status: 'partial',
          canonical_message_count: 1200,
          indexed_message_count: 800,
          lag_messages: 400,
          last_error: null,
          updated_at: 1765410600000,
        },
      },
      digest: {
        schedule_paused: false,
        job: {
          running: false,
          external_running: false,
          action: null,
          run_id: null,
          started_at_ms: null,
          finished_at_ms: null,
          last_result: null,
          last_error: null,
        },
        latest_run: null,
      },
      web_search: { available: true, provider: 'tinyfish' },
      notifications: {
        ...mockOverview.notifications,
        monitor_state: { last_status: 'online', last_checked_at: '2026-12-22T23:00:00+08:00' },
      },
    })
    vi.mocked(adminApi.triggerSemanticUpdate).mockResolvedValue({
      started: true,
      job: { running: true, mode: 'rebuild', last_started_at_ms: 1765411300000, last_finished_at_ms: null, last_result: null, last_error: null },
    })
    vi.mocked(adminApi.checkWebModel).mockResolvedValue({ model: 'deepseek-flash' })
    vi.mocked(adminApi.deleteProfile).mockResolvedValue({
      ...mockConfig,
      catalog_revision: 'rev-after-delete',
      model_profiles: mockConfig.model_profiles.filter(p => p.id !== 'deepseek-flash'),
    })
    vi.mocked(adminApi.importDiagnostics).mockResolvedValue({
      total: 1,
      batches: [
        {
          batch_id: 'batch-1',
          source_file: '群聊(10001).json',
          source_id: 'src-1',
          session_id: 'qq:10001',
          started_at: '2026-12-22T10:00:00+08:00',
          finished_at: '2026-12-22T10:00:05+08:00',
          received_count: 100,
          inserted_count: 98,
          duplicate_count: 1,
          conflict_count: 0,
          error_count: 1,
          status: 'completed',
          error_message: null,
          errors: [
            { error_id: 'e1', error_code: 'BAD_RECORD', error_message: 'missing timestamp', source_record_index: 5, raw_locator: 'messages[5]' },
          ],
        },
      ],
    })

    const wrapper = mount(AdminConsole, { attachTo: document.body })
    await flushPromises()

    // 总览页：展示掉线巡检、TinyFish 状态、断点续建与全量重建二次确认、每日日报开关与直达按钮
    expect(wrapper.text()).toContain('TinyFish 已就绪')
    expect(wrapper.find('[data-testid="admin-trigger-semantic-resume"]').exists()).toBe(true)
    await wrapper.find('[data-testid="admin-trigger-semantic-resume"]').trigger('click')
    await flushPromises()
    expect(adminApi.triggerSemanticUpdate).toHaveBeenCalledWith('resume')

    await wrapper.find('[data-testid="admin-trigger-semantic-rebuild"]').trigger('click')
    await wrapper.find('[data-testid="admin-confirm-semantic-rebuild"]').trigger('click')
    await flushPromises()
    expect(adminApi.triggerSemanticUpdate).toHaveBeenCalledWith('rebuild')

    await wrapper.find('[data-testid="admin-toggle-digest-schedule"]').trigger('click')
    await flushPromises()
    expect(adminApi.patchConfig).toHaveBeenCalledWith({ digest: { schedule_paused: true } })

    await wrapper.find('[data-testid="admin-open-digest"]').trigger('click')
    expect(wrapper.emitted('openDigest')).toBeTruthy()

    // 模型页：单模型测试 + 二次确认删除
    await wrapper.find('[data-testid="admin-nav-models"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="admin-test-profile-deepseek-flash"]').trigger('click')
    await flushPromises()
    expect(adminApi.checkWebModel).toHaveBeenCalledWith('deepseek-flash')
    expect(wrapper.text()).toContain('连接测试成功')

    await wrapper.find('[data-testid="admin-delete-profile-deepseek-flash"]').trigger('click')
    await wrapper.find('[data-testid="admin-confirm-delete-profile-deepseek-flash"]').trigger('click')
    await flushPromises()
    expect(adminApi.deleteProfile).toHaveBeenCalledWith('deepseek-flash', 'sample')

    // 开始与导入页：展开历史导入诊断
    await wrapper.find('[data-testid="admin-nav-setup"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="admin-toggle-import-diagnostics"]').trigger('click')
    await flushPromises()
    expect(adminApi.importDiagnostics).toHaveBeenCalledWith(20)
    expect(wrapper.text()).toContain('群聊(10001).json')
    expect(wrapper.text()).toContain('BAD_RECORD')

    // 查询详情页：导出可读日志调用 fetch
    await wrapper.find('[data-testid="admin-nav-traces"]').trigger('click')
    await flushPromises()
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response('Trivae Trace Log\n', { status: 200, headers: { 'Content-Type': 'text/plain' } }),
    )
    const createObjSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:trace-log')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    await wrapper.find('[data-testid="admin-trace-export-transcript"]').trigger('click')
    await flushPromises()
    expect(fetchSpy).toHaveBeenCalledWith('/api/admin/traces/trace-demo-1/export?view=transcript', { credentials: 'same-origin' })
    fetchSpy.mockRestore()
    createObjSpy.mockRestore()
    revokeSpy.mockRestore()
    wrapper.unmount()
  })

  it('discovers provider models, tests draft before saving, and supports auto-generated profile id', async () => {
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    vi.mocked(adminApi.discoverModels).mockResolvedValue({
      models: ['deepseek-chat', 'deepseek-reasoner'],
      total: 2,
    })
    vi.mocked(adminApi.checkWebModel).mockResolvedValue({ model: 'deepseek-chat' })
    const savedRes: AdminConfigResponseDTO = {
      ...structuredClone(mockConfig),
      catalog_revision: 'rev-after-save',
      saved_profile_id: 'deepseek-chat',
    }
    savedRes.model_profiles.push({
      id: 'deepseek-chat',
      provider: 'openai-compatible',
      model: 'deepseek-chat',
      base_url: 'https://api.megaseek.dev/v1',
      auth_type: 'api_key',
      auth_env: null,
      default_reasoning_effort: null,
      supported_reasoning_efforts: [],
      is_catalog_default: false,
      ready: true,
      error_code: null,
      message: null,
    })
    vi.mocked(adminApi.saveProfile).mockResolvedValue(savedRes)

    const wrapper = mount(AdminConsole, { attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-testid="admin-nav-models"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="admin-add-model"]').trigger('click')

    const urlInput = wrapper.get('input[type="url"]')
    const keyInput = wrapper.get('input[type="password"]')
    await urlInput.setValue('https://api.megaseek.dev/v1')
    await keyInput.setValue('sk-megaseek-test')

    await wrapper.get('[data-testid="admin-fetch-models"]').trigger('click')
    await flushPromises()
    expect(adminApi.discoverModels).toHaveBeenCalledWith({
      provider: 'openai-compatible',
      base_url: 'https://api.megaseek.dev/v1',
      api_key: 'sk-megaseek-test',
      profile_id: undefined,
    })
    expect(wrapper.get('[data-testid="admin-discovered-models"]').text()).toContain('deepseek-chat')

    await wrapper.get('[data-testid="admin-discovered-model-deepseek-chat"]').trigger('click')
    expect((wrapper.get('#admin-editor-model-id').element as HTMLInputElement).value).toBe('deepseek-chat')

    await wrapper.get('[data-testid="admin-test-draft"]').trigger('click')
    await flushPromises()
    expect(adminApi.checkWebModel).toHaveBeenCalledWith({
      draft: {
        id: '',
        provider: 'openai-compatible',
        model: 'deepseek-chat',
        base_url: 'https://api.megaseek.dev/v1',
        api_key: 'sk-megaseek-test',
      },
    })
    expect(wrapper.get('[data-testid="admin-draft-check-notice"]').text()).toContain('deepseek-chat')

    // 留空配置名称直接保存
    await wrapper.findAll('form')[1]!.trigger('submit')
    await flushPromises()
    expect(adminApi.saveProfile).toHaveBeenCalledWith(
      {
        id: '',
        provider: 'openai-compatible',
        model: 'deepseek-chat',
        base_url: 'https://api.megaseek.dev/v1',
        api_key: 'sk-megaseek-test',
      },
      false,
      'sample',
    )
    expect(wrapper.text()).toContain('deepseek-chat 已保存')
    expect(wrapper.text()).toContain('api.megaseek.dev')
    wrapper.unmount()
  })

  it('invalidates stale model discovery and draft check results when editor credentials change', async () => {
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    let resolveStaleDiscover!: (value: { models: string[]; total: number }) => void
    vi.mocked(adminApi.discoverModels).mockReturnValueOnce(
      new Promise(resolve => { resolveStaleDiscover = resolve }),
    )
    vi.mocked(adminApi.checkWebModel).mockResolvedValue({ model: 'deepseek-chat' })

    const wrapper = mount(AdminConsole, { attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-testid="admin-nav-models"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="admin-add-model"]').trigger('click')

    const urlInput = wrapper.get('input[type="url"]')
    const keyInput = wrapper.get('input[type="password"]')
    const modelInput = wrapper.get('#admin-editor-model-id')
    await urlInput.setValue('https://old.example.test/v1')
    await keyInput.setValue('sk-old-key')

    // 发起旧接口模型拉取后立即改换接口地址；旧响应延迟返回时必须被丢弃且不自动回填模型
    await wrapper.get('[data-testid="admin-fetch-models"]').trigger('click')
    await urlInput.setValue('https://new.example.test/v1')
    resolveStaleDiscover({ models: ['stale-only-model'], total: 1 })
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-discovered-models"]').exists()).toBe(false)
    expect((modelInput.element as HTMLInputElement).value).toBe('')

    // 草稿测试成功后修改 API Key 或模型 ID，必须立即清除成功提示
    await modelInput.setValue('deepseek-chat')
    await wrapper.get('[data-testid="admin-test-draft"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-draft-check-notice"]').exists()).toBe(true)

    await keyInput.setValue('sk-changed-key')
    await flushPromises()
    expect(wrapper.find('[data-testid="admin-draft-check-notice"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('syncs provider reasoning efforts and supports clearing override back to model default', async () => {
    window.history.replaceState(null, '', '/admin?tab=models')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    const initial = structuredClone(mockConfig)
    initial.model_profiles[0]!.supported_reasoning_efforts = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']
    initial.model_profiles[0]!.default_reasoning_effort = 'low'
    initial.config.models.reasoning_effort = 'xhigh'
    vi.mocked(adminApi.getConfig).mockResolvedValueOnce(initial)

    const synced = structuredClone(initial)
    synced.catalog_revision = 'rev-synced'
    synced.model_profiles[1]!.supported_reasoning_efforts = ['low', 'high', 'max']
    synced.model_profiles[1]!.default_reasoning_effort = 'high'
    vi.mocked(adminApi.syncModelCapabilities).mockResolvedValueOnce({
      ...synced,
      sync: { synced: ['gpt-6.2-sol', 'deepseek-flash'], skipped: [], changed: true },
    })
    vi.mocked(adminApi.patchConfig).mockResolvedValueOnce({
      ...synced,
      config: { ...synced.config, models: { ...synced.config.models, reasoning_effort: null } },
    })

    const wrapper = mount(AdminConsole)
    await flushPromises()
    await wrapper.get('[data-testid="admin-nav-models"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="admin-profile-efforts-gpt-6.2-sol"]').text()).toContain('xhigh')
    expect(wrapper.get('[data-testid="admin-profile-efforts-gpt-6.2-sol"]').text()).toContain('ultra')

    // 一键同步思考强度（必须携带当前 revision 防止覆盖其他标签页并发修改）
    await wrapper.get('[data-testid="admin-sync-capabilities"]').trigger('click')
    await flushPromises()
    expect(adminApi.syncModelCapabilities).toHaveBeenCalledWith('sample')
    expect(wrapper.get('[data-testid="admin-profile-efforts-deepseek-flash"]').text()).toContain('high（默认）')

    // 清空思考强度覆盖，恢复「跟随模型默认」
    await wrapper.get('[data-testid="admin-chatgpt-reasoning-effort"]').setValue('')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(adminApi.patchConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        revision: 'rev-synced',
        models: expect.objectContaining({
          reasoning_effort: null,
        }),
      }),
    )
    wrapper.unmount()
  })

  it('allows setting model context window tokens and renders effective window on profile card', async () => {
    window.history.replaceState(null, '', '/admin?tab=models')
    vi.mocked(adminApi.authStatus).mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    const initial = structuredClone(mockConfig) as unknown as import('@/types/admin').AdminConfigResponseDTO
    initial.model_profiles[1]!.effective_context_window_tokens = 1_000_000
    vi.mocked(adminApi.getConfig).mockResolvedValueOnce(initial)
    const afterSave = structuredClone(initial)
    afterSave.catalog_revision = 'rev-ctx'
    afterSave.model_profiles.push({
      id: 'megaseek-ds', provider: 'openai-compatible', model: 'deepseek-v4.1-flash',
      base_url: 'https://api.megaseek.dev/v1', auth_type: 'api_key', auth_env: null,
      default_reasoning_effort: null, supported_reasoning_efforts: [],
      model_context_window_tokens: 200_000, effective_context_window_tokens: 200_000,
      is_catalog_default: false, ready: true, error_code: null, message: null,
    })
    vi.mocked(adminApi.discoverModels).mockResolvedValueOnce({
      models: ['model-a', 'model-b'],
      total: 2,
      model_capabilities: {
        'model-a': { supported_reasoning_efforts: [], context_window_tokens: 131_072 },
        'model-b': { supported_reasoning_efforts: [], context_window_tokens: 32_768 },
      },
    })
    vi.mocked(adminApi.saveProfile).mockResolvedValueOnce({ ...afterSave, saved_profile_id: 'megaseek-ds' })

    const wrapper = mount(AdminConsole)
    await flushPromises()
    await wrapper.get('[data-testid="admin-nav-models"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('1M')

    await wrapper.get('[data-testid="admin-add-model"]').trigger('click')
    await wrapper.get('input[type="url"]').setValue('https://api.megaseek.dev/v1')
    await wrapper.get('input[type="password"]').setValue('sk-megaseek')
    await wrapper.get('[data-testid="admin-fetch-models"]').trigger('click')
    await flushPromises()

    // 切换不同自动识别窗口的模型时仅更新占位提示，不将旧模型窗口写死为手动覆盖
    await wrapper.get('[data-testid="admin-discovered-model-model-a"]').trigger('click')
    const ctxInput = wrapper.get('[data-testid="admin-editor-context-window"]')
    expect(ctxInput.attributes('placeholder')).toContain('131072')
    expect((ctxInput.element as HTMLInputElement).value).toBe('')
    await wrapper.get('[data-testid="admin-discovered-model-model-b"]').trigger('click')
    expect(ctxInput.attributes('placeholder')).toContain('32768')
    expect((ctxInput.element as HTMLInputElement).value).toBe('')

    // 手动输入 200000 和 1000000 均必须通过原生 HTML5 表单校验（step=1, min=1）
    await wrapper.get('#admin-editor-model-id').setValue('deepseek-v4.1-flash')
    await ctxInput.setValue('1000000')
    const profileForm = wrapper.findAll('form')[1]!.element as HTMLFormElement
    expect(profileForm.checkValidity()).toBe(true)
    await ctxInput.setValue('200000')
    expect(profileForm.checkValidity()).toBe(true)
    profileForm.requestSubmit()
    await flushPromises()
    expect(adminApi.saveProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        model: 'deepseek-v4.1-flash',
        model_context_window_tokens: '200000',
      }),
      false,
      'sample',
    )
    expect(wrapper.text()).toContain('200k')
    wrapper.unmount()
  })

})
