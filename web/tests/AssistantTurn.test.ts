// @vitest-environment happy-dom

import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import AssistantTurn from '@/components/chat/AssistantTurn.vue'
import type { AssistantItem } from '@/stores/chat'

const trustedUrl = 'https://github.com/example/repo?tab=readme#overview'

function assistantItem(sources: AssistantItem['sources']): AssistantItem {
  return {
    id: 'assistant-1',
    role: 'assistant',
    answer: `可信链接：${trustedUrl}，错误扩展：${trustedUrl}ABC。`,
    blocks: [],
    status: 'completed',
    degraded: false,
    sources,
    limitations: [],
    traceId: null,
    startedAt: 1_725_000_000_000,
    durationMs: null,
    processProjection: null,
    interrupted: false,
  }
}

describe('AssistantTurn rendering, unified citations, and follow-up quotes', () => {
  afterEach(() => vi.restoreAllMocks())

  it('emits inspect-source when clicking a trailing paragraph citation or inline badge', async () => {
    const item = assistantItem([
      { index: 2, kind: 'structured', evidence_ids: ['e2'], relations: ['supports'], locator_kind: 'aggregate', locator: 'count', value: 2 },
    ])
    item.answer = '两条消息。'
    item.messageOrdinal = 3
    item.answerBlocks = [{ block_id: 'b1', text: item.answer, source_indices: [2] }]
    const wrapper = mount(AssistantTurn, { props: { item, conversationId: 'conv-1' } })
    const citation = wrapper.get('[aria-label="查看来源 2"]')
    await citation.trigger('click')
    const emitted = wrapper.emitted('inspect-source')
    expect(emitted).toHaveLength(1)
    expect(emitted![0]![0]).toMatchObject({
      turnId: 'assistant-1',
      conversationId: 'conv-1',
      messageOrdinal: 3,
      selectedIndex: 2,
    })
    wrapper.unmount()
  })

  it('derives trusted URLs from source snapshots instead of answer text', () => {
    const wrapper = mount(AssistantTurn, {
      props: {
        item: assistantItem([{
          index: 1,
          kind: 'message',
          evidence_ids: ['evidence-1'],
          relations: ['supports'],
          snapshot: {
            session_display: '可信会话',
            author_display: '可信作者',
            timestamp_ms: 1_725_000_000_000,
            timezone: 'UTC',
            excerpt: 'canonical excerpt',
            excerpt_truncated: false,
            source_message_id: 'message-1',
            urls: [trustedUrl],
          },
        }]),
        conversationId: null,
      },
    })

    const answer = wrapper.find('.md-body')
    expect(answer.find('a').attributes('href')).toBe(trustedUrl)
    expect(answer.html()).not.toContain(`href="${trustedUrl}ABC"`)
  })

  it('copies the original answer, leaves unsourced URLs unlinked, and shows clipboard errors', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(writeText)
    const item = assistantItem([])
    const wrapper = mount(AssistantTurn, { props: { item, conversationId: null } })
    expect(wrapper.find('.md-body a').exists()).toBe(false)
    expect(wrapper.find('.md-body').text()).toContain(trustedUrl)
    expect(wrapper.findComponent({ name: 'SourcesBlock' }).exists()).toBe(false)
    await wrapper.get('[aria-label="复制回答"]').trigger('click')
    expect(writeText).toHaveBeenCalledWith(item.answer)
    expect(wrapper.get('[aria-label="已复制回答"]').text()).toContain('已复制')
    writeText.mockRejectedValueOnce(new Error('浏览器拒绝剪贴板权限'))
    await wrapper.get('[aria-label="已复制回答"]').trigger('click')
    expect(wrapper.get('[role="alert"]').text()).toContain('浏览器拒绝剪贴板权限')
    wrapper.unmount()
  })

  it('visibly renders error blocks, retry action, and calibration badge', async () => {
    const failed = assistantItem([])
    failed.answer = ''
    failed.status = 'failed'
    failed.blocks = [{ kind: 'error', code: 'PROVIDER_RATE_LIMIT', message: '上游限流，请稍后重试' }]
    const wrapper = mount(AssistantTurn, { props: { item: failed, conversationId: null } })
    expect(wrapper.get('[role="alert"]').text()).toContain('PROVIDER_RATE_LIMIT')
    expect(wrapper.get('[role="alert"]').text()).toContain('上游限流，请稍后重试')
    const retryBtn = wrapper.findAll('button').find((b) => b.text() === '重试')
    expect(retryBtn).toBeDefined()
    await retryBtn!.trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
    wrapper.unmount()

    const calibrating = assistantItem([])
    calibrating.status = 'running'
    calibrating.calibrating = true
    const calWrapper = mount(AssistantTurn, { props: { item: calibrating, conversationId: null } })
    expect(calWrapper.get('[role="status"]').text()).toContain('正在核验来源与表述')
    expect(calWrapper.get('.answer-calibrating').text()).toContain('正在核验来源与链接')
    calWrapper.unmount()
  })

  it('renders unified inline badges (no dashed quote underlines), hides redundant trailing sources, and strips markers on copy', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(writeText)
    const item = assistantItem([
      { index: 1, kind: 'structured', evidence_ids: ['e1'], relations: ['supports'], locator_kind: 'aggregate', locator: 'c1', value: 1 },
      { index: 2, kind: 'structured', evidence_ids: ['e2'], relations: ['supports'], locator_kind: 'aggregate', locator: 'c2', value: 2 },
    ])
    item.answer = '群友评价「跟里面的大牛交流」[[cite:1]]，详见总结[[cite:2]]。'
    item.answerBlocks = [{ block_id: 'b1', text: item.answer, source_indices: [1, 2] }]
    const wrapper = mount(AssistantTurn, { props: { item, conversationId: null } })

    expect(wrapper.find('.citation-links').exists()).toBe(false)
    expect(wrapper.find('.inline-quote-cite').exists()).toBe(false)
    const badge1 = wrapper.get('button.inline-cite-badge[data-cite-index="1"]')
    const badge2 = wrapper.get('button.inline-cite-badge[data-cite-index="2"]')
    expect(badge1.text()).toBe('1')
    expect(badge2.text()).toBe('2')

    await badge1.trigger('click')
    await badge2.trigger('click')
    expect(wrapper.emitted('inspect-source')!.map((e) => (e[0] as { selectedIndex: number }).selectedIndex)).toEqual([1, 2])

    await wrapper.get('[aria-label="复制回答"]').trigger('click')
    expect(writeText).toHaveBeenCalledWith('群友评价「跟里面的大牛交流」，详见总结。')
    wrapper.unmount()

    // 流式输出阶段隐藏尚未编译的原始 handle（如 [m3-5] / （m3-5、m3-6））。
    const streaming = assistantItem([])
    streaming.status = 'running'
    streaming.answer = '### 架构收敛\n\n- **要点一**：「原话」[m3-5]\n- **要点二**：概述（m3-5、m3-6）。'
    const streamWrapper = mount(AssistantTurn, { props: { item: streaming, conversationId: null } })
    expect(streamWrapper.get('.md-body h3').text()).toBe('架构收敛')
    expect(streamWrapper.findAll('.md-body li')).toHaveLength(2)
    expect(streamWrapper.get('.md-body').text()).not.toContain('m3-5')
    expect(streamWrapper.get('.md-body').text()).not.toContain('m3-6')
    streamWrapper.unmount()
  })

  it('renders multi-block Markdown and supports section quote follow-up with bound source indices', async () => {
    const item = assistantItem([
      {
        index: 1,
        kind: 'message',
        evidence_ids: ['e1'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'JoyeBot',
          timestamp_ms: 1_725_000_000_000,
          timezone: 'UTC',
          excerpt: `架构收敛参考 ${trustedUrl}`,
          excerpt_truncated: false,
          source_message_id: 'm1',
          urls: [trustedUrl],
        },
      },
    ])
    item.messageOrdinal = 5
    const section = `### 架构与运行层\n\n核心主线一句话说明[[cite:1]]。\n\n- **Harness 变轻**：「更少花活」[[cite:1]]，见 ${trustedUrl}\n- **沙箱变厚**：隔离下沉到运行时[[cite:1]]`
    item.answer = `总体结论[[cite:1]]。\n\n${section}`
    item.answerBlocks = [
      { block_id: 'claim-1', text: '总体结论[[cite:1]]。', source_indices: [1] },
      { block_id: 'claim-2', text: section, source_indices: [1] },
    ]
    const wrapper = mount(AssistantTurn, { props: { item, conversationId: 'conv-1' } })
    const blocks = wrapper.findAll('section.answer-block')
    expect(blocks).toHaveLength(2)
    expect(blocks[1]!.get('h3').text()).toBe('架构与运行层')
    expect(blocks[1]!.findAll('ul > li')).toHaveLength(2)
    expect(blocks[1]!.get('a').attributes('href')).toBe(trustedUrl)
    expect(blocks[1]!.findAll('button.inline-cite-badge[data-cite-index="1"]')).toHaveLength(3)
    expect(blocks[1]!.find('.citation-links').exists()).toBe(false)

    await blocks[1]!.get('button.block-followup-btn').trigger('click')
    const quoted = wrapper.emitted('quote-followup')
    expect(quoted).toHaveLength(1)
    expect(quoted![0]![0]).toMatchObject({
      sourceMessageOrdinal: 5,
      sourceIndices: [1],
    })
    expect((quoted![0]![0] as { text: string }).text).toContain('架构与运行层')
    expect((quoted![0]![0] as { text: string }).text).not.toContain('[[cite:')
    wrapper.unmount()
  })

  it('collects intersected block and inline badge source indices accurately across blocks', async () => {
    const sources: AssistantItem['sources'] = Array.from({ length: 8 }, (_, idx) => ({
      index: idx + 1,
      kind: 'structured' as const,
      evidence_ids: [`e${idx + 1}`],
      relations: ['supports'],
      locator_kind: 'aggregate',
      locator: `k${idx + 1}`,
      value: idx + 1,
    }))
    const item = assistantItem(sources)
    item.messageOrdinal = 4
    item.answer = '段落一。\n\n段落二[[cite:7]]。\n\n段落三[[cite:8]]。'
    item.answerBlocks = [
      { block_id: 'b1', text: '段落一。', source_indices: [1, 2] },
      { block_id: 'b2', text: '段落二[[cite:7]]。', source_indices: [6, 7] },
      { block_id: 'b3', text: '段落三[[cite:8]]。', source_indices: [8] },
    ]
    const wrapper = mount(AssistantTurn, { attachTo: document.body, props: { item, conversationId: 'conv-1' } })
    const blocks = wrapper.findAll('section.answer-block')
    const badge7 = blocks[1]!.get('button[data-cite-index="7"]').element
    const p3 = blocks[2]!.get('.md-body p').element.firstChild!
    // 选区从 b2（命中精确行内角标 7）跨到 b3 正文（停在角标 8 之前）：应精准得到 [7, 8]，不漏 b3 也不拉入无关的 1..6。
    const fakeRange = {
      commonAncestorContainer: wrapper.get('.answer-blocks').element,
      intersectsNode: (node: Node) => node === blocks[1]!.element || node === badge7 || node === blocks[2]!.element || node === p3,
      getBoundingClientRect: () => ({ top: 100, left: 40, width: 120, height: 24 }),
    } as unknown as Range
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => fakeRange,
      toString: () => '段落二。 段落三',
      removeAllRanges: vi.fn(),
    } as unknown as Selection)

    await wrapper.get('.answer-blocks').trigger('mouseup')
    await wrapper.get('button.selection-quote-btn').trigger('click')
    const emitted = wrapper.emitted('quote-followup')
    expect(emitted).toHaveLength(1)
    expect(emitted![0]![0]).toEqual({
      text: '段落二。 段落三',
      sourceMessageOrdinal: 4,
      sourceIndices: [7, 8],
    })
    wrapper.unmount()
  })
})
