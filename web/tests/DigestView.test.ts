// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import DigestView from '@/components/digest/DigestView.vue'
import SourceSidePanel from '@/components/chat/SourceSidePanel.vue'
import { api } from '@/api/client'

vi.mock('@/api/client', () => ({
  api: {
    digests: vi.fn(),
    digestDetail: vi.fn(),
    sourceContext: vi.fn(),
    conversation: vi.fn(),
  },
}))

const mockedApi = vi.mocked(api)

describe('DigestView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.replaceState(null, '', '/digests')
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
          title: '秋招面经复盘',
          summary: '重点深挖 Agent 评测与上下文压缩。',
          why_it_matters: '提前准备高频追问。',
          action: '',
          urls: [],
          session_ids: ['qq:10001'],
          groups: ['Agent开发群'],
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

    await wrapper.find('[data-testid="digest-ask-0"]').trigger('click')
    const emitted = wrapper.emitted('ask')
    expect(emitted).toBeTruthy()
    expect(emitted![0]![0]).toMatchObject({ sessionId: 'qq:10001' })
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
