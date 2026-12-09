// @vitest-environment happy-dom

import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import SourcesBlock from '@/components/chat/SourcesBlock.vue'
import SourceSidePanel from '@/components/chat/SourceSidePanel.vue'
import { api } from '@/api/client'
import type { SourceInspectionTarget, SourceItem } from '@/types/contracts'

const messageSource: SourceItem = {
  index: 1,
  kind: 'message',
  evidence_ids: ['evidence-1'],
  relations: ['supports'],
  snapshot: {
    session_display: 'GitHub 讨论组',
    author_display: 'Alice',
    timestamp_ms: 1_725_000_000_000,
    timezone: 'UTC',
    excerpt: 'canonical source excerpt',
    excerpt_truncated: false,
    source_message_id: 'message-1',
    urls: ['https://github.com/example/repo'],
  },
}

const structuredSource: SourceItem = {
  index: 2,
  kind: 'structured',
  evidence_ids: ['evidence-2'],
  relations: ['context'],
  locator_kind: 'aggregate',
  locator: 'total_count',
  value: 42,
}

function makeTarget(overrides: Partial<SourceInspectionTarget> = {}): SourceInspectionTarget {
  return {
    turnId: 'turn-1',
    sources: [messageSource],
    conversationId: 'c1',
    traceId: 't1',
    messageOrdinal: 7,
    selectedIndex: 1,
    ...overrides,
  }
}

describe('SourcesBlock & SourceSidePanel', () => {
  afterEach(() => vi.restoreAllMocks())

  it('does not render an empty SourcesBlock and emits open on click', async () => {
    const empty = mount(SourcesBlock, { props: { sources: [] } })
    expect(empty.find('button').exists()).toBe(false)
    empty.unmount()

    const wrapper = mount(SourcesBlock, { props: { sources: [messageSource, structuredSource], active: false } })
    const btn = wrapper.get('button')
    expect(btn.attributes('aria-expanded')).toBe('false')
    expect(btn.text()).toContain('查看消息来源 · 2')
    await btn.trigger('click')
    expect(wrapper.emitted('open')).toHaveLength(1)
    expect(wrapper.emitted('open')![0]![0]).toBeNull()
    wrapper.unmount()
  })

  it('auto-loads full canonical context on open without duplicating excerpt and reuses known ordinal', async () => {
    const conversation = vi.spyOn(api, 'conversation')
    const context = vi.spyOn(api, 'sourceContext').mockResolvedValue({
      outer_before: [
        {
          internal_message_id: 'outer-q',
          session_id: 's1',
          session_display: '群',
          sender: '群友甲',
          timestamp: 900,
          content: '@JoyeBot 现在 agent 趋势是什么？',
          is_target: false,
        },
      ],
      messages: [
        {
          internal_message_id: 'm1',
          session_id: 's1',
          session_display: '群',
          sender: 'Alice',
          timestamp: 1000,
          content: '完整原消息正文，包含全部细节。',
          is_target: true,
        },
        {
          internal_message_id: 'm2',
          session_id: 's1',
          session_display: '群',
          sender: 'Bob',
          timestamp: 1050,
          content: '同组下一条补充消息',
          is_target: false,
        },
      ],
      outer_after: [
        {
          internal_message_id: 'outer-r',
          session_id: 's1',
          session_display: '群',
          sender: '群友乙',
          timestamp: 1100,
          content: '这个总结很有启发',
          is_target: false,
        },
      ],
    })

    const wrapper = mount(SourceSidePanel, {
      props: {
        target: makeTarget({ sources: [messageSource, { ...messageSource, index: 2 }] }),
      },
    })
    await flushPromises()

    expect(conversation).not.toHaveBeenCalled()
    expect(context).toHaveBeenCalledWith('c1', 7, 1, 3, 3)
    expect(wrapper.text()).toContain('转发前的群聊对话')
    expect(wrapper.text()).toContain('@JoyeBot 现在 agent 趋势是什么？')
    expect(wrapper.text()).toContain('转发后的群聊对话')
    expect(wrapper.text()).toContain('这个总结很有启发')
    // 命中原消息高亮，未命中上下文浅色弱化，且不再把旧摘录重复展示一遍。
    expect(wrapper.get('.source-ctx-msg.is-target [data-source-content]').text()).toBe('完整原消息正文，包含全部细节。')
    expect(wrapper.findAll('.source-ctx-msg.is-context')).toHaveLength(3)
    expect(wrapper.text()).not.toContain('canonical source excerpt')

    // 切换到来源 [2] 后自动加载 [2]，切回 [1] 命中缓存不重复请求。
    await wrapper.findAll('[role="tab"]')[1]!.trigger('click')
    expect(wrapper.emitted('select')).toEqual([[2]])
    await wrapper.setProps({ target: makeTarget({ sources: [messageSource, { ...messageSource, index: 2 }], selectedIndex: 2 }) })
    await flushPromises()
    expect(context).toHaveBeenCalledWith('c1', 7, 2, 3, 3)

    await wrapper.setProps({ target: makeTarget({ sources: [messageSource, { ...messageSource, index: 2 }], selectedIndex: 1 }) })
    await flushPromises()
    expect(context).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('resolves ordinal once when omitted and allows explicit reread after failure', async () => {
    vi.spyOn(api, 'conversation')
      .mockRejectedValueOnce(new Error('本地来源读取失败'))
      .mockResolvedValue({
        conversation_id: 'c1',
        created_at: '',
        updated_at: '',
        scope: null,
        messages: [{ message_id: 'm1', ordinal: 7, role: 'assistant', content: '', created_at: '', trace_id: 't1', process_projection: null }],
      })
    const context = vi
      .spyOn(api, 'sourceContext')
      .mockRejectedValueOnce(new Error('读取中断'))
      .mockResolvedValue({
        messages: [{ internal_message_id: 'm', session_id: 's', session_display: '群', sender: '作者', timestamp: 1, content: '重读成功的原文', is_target: true }],
      })

    const wrapper = mount(SourceSidePanel, {
      props: { target: makeTarget({ messageOrdinal: undefined }) },
    })
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('本地来源读取失败')
    expect(wrapper.find('[data-source-content]').exists()).toBe(false)

    await wrapper.get('.source-reread').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('读取中断')

    await wrapper.get('.source-reread').trigger('click')
    await flushPromises()
    expect(context).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[data-source-content]').text()).toBe('重读成功的原文')
    wrapper.unmount()
  })

  it('shows structured source value, forward provenance details, and unexpanded forward warning', async () => {
    const forwarded: SourceItem = {
      ...messageSource,
      snapshot: {
        ...messageSource.snapshot!,
        source_message_id: 'inside-1',
        sender_platform_id: 'u-original',
        sender_uin: '12345',
        forward: {
          root_message_id: 'qq:100:outer',
          parent_message_id: 'qq:100:outer#forward:0.1',
          path: 'content.elements[0].data.messages[1].content.elements[0].data.messages[2]',
          original_timestamp: 1_720_000_000_000,
          root_source_message_id: 'outer',
          source_file: 'raw/group(100).json',
          source_record_index: 6235,
        },
      },
    }
    const wrapper = mount(SourceSidePanel, {
      props: {
        target: makeTarget({
          sources: [forwarded, structuredSource],
          conversationId: null,
          traceId: null,
        }),
      },
    })
    const text = wrapper.text()
    expect(text).toContain('转发到本群：')
    expect(text).toContain('原始发送：')
    expect(text).toContain('内部消息 ID：inside-1')
    expect(text).toContain('发送者 ID：u-original')
    expect(text).toContain('QQ：12345')
    expect(text).toContain('外层消息：qq:100:outer')
    expect(text).toContain('直接父消息：qq:100:outer#forward:0.1')
    expect(text).toContain('来源文件：group(100).json · messages[6235].content.elements[0]')
    expect(text).not.toContain('raw/group(100).json')

    // 切换到结构化来源
    await wrapper.setProps({
      target: makeTarget({ sources: [forwarded, structuredSource], selectedIndex: 2, conversationId: null, traceId: null }),
    })
    expect(wrapper.text()).toContain('aggregate:total_count')
    expect(wrapper.text()).toContain('42')

    // 未展开转发节点提示
    const missing: SourceItem = {
      ...messageSource,
      snapshot: {
        ...messageSource.snapshot!,
        unexpanded_forward_paths: ['content.elements[0].data.messages[2].content.elements[0]'],
      },
    }
    await wrapper.setProps({
      target: makeTarget({ sources: [missing], selectedIndex: 1, conversationId: null, traceId: null }),
    })
    expect(wrapper.text()).toContain('导出 messages=[]；预览不能代表缺失正文')
    expect(wrapper.text()).toContain('content.elements[0].data.messages[2].content.elements[0]')
    expect(wrapper.text()).not.toContain('转发到本群：')
    wrapper.unmount()
  })
})
