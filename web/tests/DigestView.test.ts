// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import DigestView from '@/components/digest/DigestView.vue'
import SourceSidePanel from '@/components/chat/SourceSidePanel.vue'
import { adminApi } from '@/api/admin'
import { api } from '@/api/client'

vi.mock('@/api/client', () => ({
  api: {
    digests: vi.fn(),
    digestDetail: vi.fn(),
    sourceContext: vi.fn(),
    conversation: vi.fn(),
  },
}))

vi.mock('@/api/admin', () => ({
  adminApi: {
    authStatus: vi.fn(),
    digestStatus: vi.fn(),
    triggerDigestPreview: vi.fn(),
    triggerDigestRun: vi.fn(),
    resumeDigestRun: vi.fn(),
    sendDigestRun: vi.fn(),
    dismissDigestRun: vi.fn(),
    patchConfig: vi.fn(),
  },
}))

const mockedApi = vi.mocked(api)
const mockedAdminApi = vi.mocked(adminApi)

describe('DigestView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.replaceState(null, '', '/digests')
    mockedAdminApi.authStatus.mockResolvedValue({ auth_required: false, authenticated: false, local_only_blocked: false })
  })

  it('renders empty state when no digest runs exist', async () => {
    mockedApi.digests.mockResolvedValue({ items: [] })
    const wrapper = mount(DigestView)
    await flushPromises()
    expect(wrapper.find('[data-testid="digest-empty"]').exists()).toBe(true)
  })

  it('loads digest cards, filters by category, and emits ask payload', async () => {
    mockedApi.digests.mockResolvedValue({
      items: [
        {
          run_id: '20261221-220000-abc',
          day: '2026-12-21',
          status: 'sent',
          item_count: 2,
          group_count: 1,
          root_message_count: 88,
          window_start: '2026-12-20T22:00:00+08:00',
          window_end: '2026-12-21T22:00:00+08:00',
          sent_at: '2026-12-21T22:02:00+08:00',
          groups: ['Agent开发群'],
          preview_titles: ['开源代理工具', '秋招面经复盘'],
        },
      ],
    })
    mockedApi.digestDetail.mockResolvedValue({
      run_id: '20261221-220000-abc',
      day: '2026-12-21',
      status: 'sent',
      sent_at: '2026-12-21T22:02:00+08:00',
      window_start: '2026-12-20T22:00:00+08:00',
      window_end: '2026-12-21T22:00:00+08:00',
      group_count: 1,
      root_message_count: 88,
      items: [
        {
          index: 0,
          category: 'tools',
          category_label: '项目与资料',
          title: '开源代理工具',
          summary: '@张三丰 和 `@张三` 以及\n```python\nimport os\n\n@张三\ndef f(): pass\n```\n\n@张三 分享后实测解决旧版语音流超时问题。',
          why_it_matters: '省去全局 TUN 冲突。',
          action: '配置按进程代理。',
          urls: ['https://github.com/example/tool'],
          session_ids: ['qq:10001'],
          groups: ['Agent开发群'],
          speakers: ['张三'],
          sources: [
            {
              id: 'm1',
              session_id: 'qq:10001',
              group: 'Agent开发群',
              time: '2026-12-21 15:00:00',
              speaker: '张三',
              context_only: false,
              quote: '实测 https://github.com/example/tool 很稳',
            },
          ],
        },
        {
          index: 1,
          category: 'career',
          category_label: '招聘与面试',
          merged: true,
          title: '秋招内推速递',
          summary: '- A公司内推\n- B公司内推',
          why_it_matters: '集中投递。',
          action: '',
          urls: [],
          session_ids: ['qq:10001', 'qq:20002'],
          groups: ['Agent开发群', '求职互助群'],
          sources: [],
        },
      ],
    })

    const wrapper = mount(DigestView)
    await flushPromises()

    expect(wrapper.findAll('.digest-card')).toHaveLength(2)
    expect(wrapper.text()).toContain('https://github.com/example/tool')
    expect(wrapper.text()).toContain('展开原始发言（1 条引用）')
    expect(wrapper.find('.digest-speaker-tag').text()).toBe('@张三')
    const bodyMentions = wrapper.findAll('.digest-card-body .speaker-mention')
    expect(bodyMentions).toHaveLength(1)
    expect(bodyMentions[0]!.text()).toBe('@张三')

    // 单群卡片追问锁定单群；跨群汇总速递卡追问放开全群范围并点明来源群
    await wrapper.find('[data-testid="digest-ask-0"]').trigger('click')
    await wrapper.find('[data-testid="digest-ask-1"]').trigger('click')
    const emitted = wrapper.emitted('ask')
    expect(emitted).toBeTruthy()
    expect(emitted![0]![0]).toMatchObject({ sessionId: 'qq:10001' })
    expect(emitted![1]![0]).toMatchObject({ sessionId: null })
    expect((emitted![1]![0] as { prompt: string }).prompt).toContain('Agent开发群、求职互助群')
  })

  it('syncs selected digest detail on browser popstate back and forward navigation', async () => {
    mockedApi.digests.mockResolvedValue({
      items: [
        {
          run_id: 'run-a',
          day: '2026-12-21',
          status: 'sent',
          item_count: 1,
          group_count: 1,
          root_message_count: 20,
          window_start: '2026-12-20T22:00:00+08:00',
          window_end: '2026-12-21T22:00:00+08:00',
          sent_at: '2026-12-21T22:01:00+08:00',
          groups: ['群A'],
          preview_titles: ['话题A'],
        },
        {
          run_id: 'run-b',
          day: '2026-12-20',
          status: 'sent',
          item_count: 1,
          group_count: 1,
          root_message_count: 15,
          window_start: '2026-12-19T22:00:00+08:00',
          window_end: '2026-12-20T22:00:00+08:00',
          sent_at: '2026-12-20T22:01:00+08:00',
          groups: ['群B'],
          preview_titles: ['话题B'],
        },
      ],
    })
    mockedApi.digestDetail.mockImplementation(async (runId: string) => ({
      run_id: runId,
      day: runId === 'run-a' ? '2026-12-21' : '2026-12-20',
      status: 'sent',
      sent_at: '2026-12-21T22:01:00+08:00',
      window_start: '2026-12-20T22:00:00+08:00',
      window_end: '2026-12-21T22:00:00+08:00',
      group_count: 1,
      root_message_count: 20,
      items: [
        {
          index: 0,
          category: 'tools',
          category_label: '项目与资料',
          title: runId === 'run-a' ? '日报A专属内容' : '日报B专属内容',
          summary: '正文',
          why_it_matters: '',
          action: '',
          urls: [],
          session_ids: [],
          groups: [],
          sources: [],
        },
      ],
    }))

    const wrapper = mount(DigestView)
    await flushPromises()
    expect(wrapper.text()).toContain('日报A专属内容')

    const runButtons = wrapper.findAll('.digest-run-item')
    await runButtons[1]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('日报B专属内容')
    expect(window.location.search).toContain('run_id=run-b')

    const pushSpy = vi.spyOn(window.history, 'pushState')
    window.history.replaceState(null, '', '/digests?run_id=run-a')
    window.dispatchEvent(new PopStateEvent('popstate'))
    await flushPromises()
    expect(wrapper.text()).toContain('日报A专属内容')
    expect(pushSpy).not.toHaveBeenCalled()

    window.history.replaceState(null, '', '/digests?run_id=run-b')
    window.dispatchEvent(new PopStateEvent('popstate'))
    await flushPromises()
    expect(wrapper.text()).toContain('日报B专属内容')
    expect(pushSpy).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('triggers digest preview, polls until completion, toggles schedule, and supports resume/send actions', async () => {
    vi.useFakeTimers()
    try {
      mockedApi.digests.mockResolvedValue({ items: [] })
      mockedAdminApi.authStatus.mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
      mockedAdminApi.digestStatus.mockResolvedValue({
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
        schedule_paused: false,
        effective_model: { status: 'ready', profile_id: 'deepseek-flash', model: 'deepseek-flash' },
        mail_configured: true,
        recipient: 'owner@example.com',
        mail_error: null,
        runs: [
          {
            run_id: '20261222-fail',
            kind: 'formal',
            day: '2026-12-22',
            status: 'generation_failed',
            created_at: '2026-12-22T22:00:00+08:00',
            sent_at: null,
            last_error: 'HTTP 402',
            has_report: false,
            item_count: null,
            root_message_count: null,
            completed_batches: 3,
            can_resume: true,
            can_send: false,
            can_dismiss: true,
          },
          {
            run_id: '20261221-ready',
            kind: 'formal',
            day: '2026-12-21',
            status: 'send_not_submitted',
            created_at: '2026-12-21T22:00:00+08:00',
            sent_at: null,
            last_error: 'SMTP timeout',
            has_report: true,
            item_count: 2,
            root_message_count: 30,
            completed_batches: null,
            can_resume: false,
            can_send: true,
            can_dismiss: false,
          },
        ],
      })
      mockedAdminApi.patchConfig.mockResolvedValue({} as never)
      mockedAdminApi.triggerDigestPreview.mockResolvedValue({
        started: true,
        job: {
          running: true,
          external_running: false,
          action: 'preview',
          run_id: 'preview-new',
          started_at_ms: 1766400000000,
          finished_at_ms: null,
          last_result: null,
          last_error: null,
          progress: {
            phase: 'batch',
            completed: 3,
            total: 6,
            batch_index: 4,
            batch_count: 5,
            group: '快乐的小奶龙',
            reused_batches: 2,
            message: '正在阅读第 4/5 批：快乐的小奶龙',
          },
        },
      })
      mockedAdminApi.resumeDigestRun.mockResolvedValue({
        started: true,
        job: {
          running: true,
          external_running: false,
          action: 'resume',
          run_id: '20261222-fail',
          started_at_ms: 1766400001000,
          finished_at_ms: null,
          last_result: null,
          last_error: null,
        },
      })
      mockedAdminApi.sendDigestRun.mockResolvedValue({
        started: true,
        job: {
          running: true,
          external_running: false,
          action: 'send',
          run_id: '20261221-ready',
          started_at_ms: 1766400002000,
          finished_at_ms: null,
          last_result: null,
          last_error: null,
        },
      })

      const wrapper = mount(DigestView)
      await flushPromises()
      expect(wrapper.find('[data-testid="digest-ops-bar"]').exists()).toBe(true)
      // 默认不自动展开冗长任务报错面板，改为顶部一行轻量待处理提示条
      expect(wrapper.find('[data-testid="digest-runs-panel"]').exists()).toBe(false)
      const strip = wrapper.find('[data-testid="digest-actionable-strip"]')
      expect(strip.exists()).toBe(true)
      expect(strip.text()).toContain('已保留 3 批进度')
      expect(wrapper.find('[data-testid="digest-strip-resume-20261222-fail"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="digest-strip-dismiss-20261222-fail"]').exists()).toBe(true)

      // 手动展开任务记录面板后可见完整操作按钮
      await wrapper.find('[data-testid="digest-toggle-runs"]').trigger('click')
      expect(wrapper.find('[data-testid="digest-runs-panel"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="digest-resume-20261222-fail"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="digest-send-20261221-ready"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="digest-dismiss-20261222-fail"]').exists()).toBe(true)

      // 编辑并保存自定义阅读偏好
      await wrapper.find('[data-testid="digest-toggle-prefs"]').trigger('click')
      expect(wrapper.find('[data-testid="digest-prefs-panel"]').exists()).toBe(true)
      await wrapper.find('[data-testid="digest-prefs-input"]').setValue('关注开源工具链接，跳过游戏排障')
      await wrapper.find('[data-testid="digest-prefs-save"]').trigger('click')
      await flushPromises()
      expect(mockedAdminApi.patchConfig).toHaveBeenCalledWith({
        digest: { preferences: '关注开源工具链接，跳过游戏排障' },
      })

      // 切换定时日报开关
      await wrapper.find('[data-testid="digest-toggle-schedule"]').trigger('click')
      await flushPromises()
      expect(mockedAdminApi.patchConfig).toHaveBeenCalledWith({ digest: { schedule_paused: true } })

      // 触发指定日期预览并轮询到完成，自动刷新往期日报列表
      await wrapper.find('[data-testid="digest-date-input"]').setValue('2026-12-22')
      mockedAdminApi.digestStatus.mockResolvedValueOnce({
        job: {
          running: true,
          external_running: false,
          action: 'preview',
          run_id: 'preview-new',
          started_at_ms: 1766400000000,
          finished_at_ms: null,
          last_result: null,
          last_error: null,
          progress: {
            phase: 'batch',
            completed: 3,
            total: 6,
            batch_index: 4,
            batch_count: 5,
            group: '快乐的小奶龙',
            reused_batches: 2,
            message: '正在阅读第 4/5 批：快乐的小奶龙',
          },
        },
        schedule_paused: true,
        effective_model: { status: 'ready', profile_id: 'deepseek-flash', model: 'deepseek-flash' },
        mail_configured: true,
        recipient: 'owner@example.com',
        mail_error: null,
        runs: [],
      })
      await wrapper.find('[data-testid="digest-trigger-preview"]').trigger('click')
      await flushPromises()
      expect(mockedAdminApi.triggerDigestPreview).toHaveBeenCalledWith({ date: '2026-12-22' })
      expect(wrapper.find('[data-testid="digest-running-banner"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="digest-progress-pct"]').text()).toBe('50%')
      expect(wrapper.find('[data-testid="digest-running-banner"]').text()).toContain('正在阅读第 4/5 批：快乐的小奶龙')
      expect(wrapper.find('[data-testid="digest-running-banner"]').text()).toContain('已复用 2 批')
      expect(wrapper.find('[data-testid="digest-progress-fill"]').attributes('style')).toContain('width: 50%')

      mockedAdminApi.digestStatus.mockResolvedValueOnce({
        job: {
          running: false,
          external_running: false,
          action: 'preview',
          run_id: 'preview-new',
          started_at_ms: 1766400000000,
          finished_at_ms: 1766400005000,
          last_result: { status: 'preview', run_id: 'preview-new' },
          last_error: null,
        },
        schedule_paused: true,
        effective_model: { status: 'ready', profile_id: 'deepseek-flash', model: 'deepseek-flash' },
        mail_configured: true,
        recipient: 'owner@example.com',
        mail_error: null,
        runs: [],
      })
      mockedApi.digests.mockResolvedValueOnce({
        items: [
          {
            run_id: 'preview-new',
            day: '2026-12-22',
            status: 'preview',
            item_count: 1,
            group_count: 1,
            root_message_count: 10,
            window_start: '2026-12-22T00:00:00+08:00',
            window_end: '2026-12-23T00:00:00+08:00',
            sent_at: null,
            groups: ['技术群'],
            preview_titles: ['刚生成的预览话题'],
          },
        ],
      })
      mockedApi.digestDetail.mockResolvedValueOnce({
        run_id: 'preview-new',
        day: '2026-12-22',
        status: 'preview',
        sent_at: null,
        window_start: '2026-12-22T00:00:00+08:00',
        window_end: '2026-12-23T00:00:00+08:00',
        group_count: 1,
        root_message_count: 10,
        items: [
          {
            index: 0,
            category: 'tools',
            category_label: '项目与资料',
            title: '刚生成的预览话题',
            summary: '预览正文内容',
            why_it_matters: '',
            action: '',
            urls: [],
            session_ids: [],
            groups: ['技术群'],
            sources: [],
          },
        ],
      })
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      expect(wrapper.text()).toContain('刚生成的预览话题')
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('reports real persisted failure when an external digest run finishes with error', async () => {
    vi.useFakeTimers()
    try {
      mockedApi.digests.mockResolvedValue({ items: [] })
      mockedAdminApi.authStatus.mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
      mockedAdminApi.digestStatus.mockResolvedValueOnce({
        job: {
          running: false,
          external_running: true,
          action: null,
          run_id: null,
          started_at_ms: null,
          finished_at_ms: null,
          last_result: null,
          last_error: null,
        },
        schedule_paused: false,
        effective_model: { status: 'ready', profile_id: 'deepseek-flash', model: 'deepseek-flash' },
        mail_configured: true,
        recipient: 'owner@example.com',
        mail_error: null,
        runs: [
          {
            run_id: '20261223-today-sent',
            kind: 'formal',
            day: '2026-12-23',
            status: 'sent',
            created_at: '2026-12-23T22:00:00+08:00',
            sent_at: '2026-12-23T22:01:00+08:00',
            last_error: null,
            has_report: true,
            item_count: 1,
            root_message_count: 10,
            can_resume: false,
            can_send: false,
          },
          {
            run_id: '20261222-ext-fail',
            kind: 'formal',
            day: '2026-12-22',
            status: 'generating',
            created_at: '2026-12-22T22:00:00+08:00',
            sent_at: null,
            last_error: null,
            has_report: false,
            item_count: null,
            root_message_count: null,
            can_resume: false,
            can_send: false,
          },
        ],
      })

      const wrapper = mount(DigestView)
      await flushPromises()
      expect(wrapper.find('[data-testid="digest-running-banner"]').exists()).toBe(true)

      mockedAdminApi.digestStatus.mockResolvedValueOnce({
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
        schedule_paused: false,
        effective_model: { status: 'ready', profile_id: 'deepseek-flash', model: 'deepseek-flash' },
        mail_configured: true,
        recipient: 'owner@example.com',
        mail_error: null,
        runs: [
          {
            run_id: '20261223-today-sent',
            kind: 'formal',
            day: '2026-12-23',
            status: 'sent',
            created_at: '2026-12-23T22:00:00+08:00',
            sent_at: '2026-12-23T22:01:00+08:00',
            last_error: null,
            has_report: true,
            item_count: 1,
            root_message_count: 10,
            can_resume: false,
            can_send: false,
          },
          {
            run_id: '20261222-ext-fail',
            kind: 'formal',
            day: '2026-12-22',
            status: 'generation_failed',
            created_at: '2026-12-22T22:00:00+08:00',
            sent_at: null,
            last_error: 'HTTP 402 Insufficient Balance',
            has_report: false,
            item_count: null,
            root_message_count: null,
            can_resume: true,
            can_send: false,
          },
        ],
      })
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      // 即使今天 12-23 已成功且排在列表第一条，外部续跑昨天 12-22 失败时必须精准报出 12-22 的真实失败
      expect(wrapper.text()).toContain('2026-12-22')
      expect(wrapper.text()).toContain('HTTP 402 Insufficient Balance')
      expect(wrapper.text()).not.toContain('日报预览已生成')
      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not count superseded non-resumable failed runs in the actionable badge', async () => {
    mockedApi.digests.mockResolvedValue({ items: [] })
    mockedAdminApi.authStatus.mockResolvedValue({ auth_required: false, authenticated: true, local_only_blocked: false })
    mockedAdminApi.digestStatus.mockResolvedValue({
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
      schedule_paused: false,
      effective_model: { status: 'ready', profile_id: 'gpt-6.3-astra', model: 'gpt-6.3-astra' },
      mail_configured: true,
      recipient: 'owner@example.com',
      mail_error: null,
      runs: [
        {
          run_id: '20261221-old-1',
          kind: 'formal',
          day: '2026-12-21',
          status: 'generation_failed',
          created_at: '2026-12-21T22:00:00+08:00',
          sent_at: null,
          last_error: 'old error',
          has_report: false,
          item_count: null,
          root_message_count: null,
          can_resume: false,
          can_send: false,
        },
        {
          run_id: '20261222-latest',
          kind: 'formal',
          day: '2026-12-21',
          status: 'generation_failed',
          created_at: '2026-12-22T17:14:00+08:00',
          sent_at: null,
          last_error: 'latest error',
          has_report: false,
          item_count: null,
          root_message_count: null,
          can_resume: true,
          can_send: false,
        },
      ],
    })

    const wrapper = mount(DigestView)
    await flushPromises()
    expect(wrapper.find('.digest-alert-badge').text()).toBe('1 待处理')
    expect(wrapper.find('[data-testid="digest-runs-panel"]').exists()).toBe(false)
    await wrapper.find('[data-testid="digest-toggle-runs"]').trigger('click')
    expect(wrapper.find('[data-testid="digest-resume-20261221-old-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="digest-resume-20261222-latest"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('SourceSidePanel web source', () => {
  it('renders clickable external web source details and blocks non-http hrefs', () => {
    const wrapper = mount(SourceSidePanel, {
      props: {
        target: {
          turnId: 'turn-1',
          conversationId: 'conv-1',
          traceId: 'trace-1',
          selectedIndex: 1,
          sources: [
            {
              index: 1,
              kind: 'web',
              evidence_ids: ['e1'],
              relations: ['supports'],
              title: 'Antigravity Proxy Guide',
              site_name: 'docs.example.com',
              url: 'https://docs.example.com/proxy',
              excerpt: 'TUN routes system traffic.',
              fetched_at: '2026-12-21T10:00:00Z',
            },
            {
              index: 2,
              kind: 'web',
              evidence_ids: ['e2'],
              relations: ['supports'],
              title: 'Unsafe',
              url: 'javascript:alert(1)',
            },
          ],
        },
      },
    })

    const webDetail = wrapper.find('[data-testid="source-web-detail"]')
    expect(webDetail.exists()).toBe(true)
    expect(webDetail.text()).toContain('Antigravity Proxy Guide')
    expect(webDetail.find('a').attributes('href')).toBe('https://docs.example.com/proxy')
    wrapper.unmount()

    const unsafeWrapper = mount(SourceSidePanel, {
      props: {
        target: {
          turnId: 'turn-2',
          conversationId: 'conv-1',
          traceId: 'trace-2',
          selectedIndex: 1,
          sources: [
            {
              index: 1,
              kind: 'web',
              evidence_ids: ['e1'],
              relations: ['supports'],
              title: 'Unsafe',
              url: 'javascript:alert(1)',
            },
          ],
        },
      },
    })
    expect(unsafeWrapper.find('[data-testid="source-web-detail"] a').exists()).toBe(false)
    expect(unsafeWrapper.find('[data-testid="source-web-detail"]').text()).toContain('javascript:alert(1)')
    unsafeWrapper.unmount()
  })
})
