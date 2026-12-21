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

  it('renders multi-block Markdown with inline citations and omits section hover clutter', async () => {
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
    expect(blocks[1]!.find('button.block-followup-btn').exists()).toBe(false)
    wrapper.unmount()
  })

  it('filters defensive limitations from reading hints while showing hit counts and time range', () => {
    const item = assistantItem([
      {
        index: 1,
        kind: 'message',
        evidence_ids: ['e1'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'Alice',
          timestamp_ms: 1_725_000_000_000,
          timezone: 'UTC',
          excerpt: '讨论内容',
          excerpt_truncated: false,
          source_message_id: 'm1',
          urls: [],
        },
      },
    ])
    item.limitations = [
      'tool_result_partial',
      'retrieval_partial',
      'retrieval_truncated',
      'coverage:partial',
      'coverage:unknown',
      'unexpanded_forward_content',
      'tool_error:TIMEOUT',
      '仅两位群友个人反馈',
    ]
    item.blocks = [
      {
        kind: 'tool',
        toolCallId: 'tc-1',
        toolName: 'lexical_search',
        status: 'completed',
        retrieval: { total_hits: 24, returned_messages: 10 },
      },
    ]
    item.resolvedTimeRange = {
      resolved_start_timestamp: 1_724_900_000_000,
      resolved_end_timestamp: 1_725_000_000_000,
    }
    const wrapper = mount(AssistantTurn, { props: { item, conversationId: 'conv-1' } })
    const hintsText = wrapper.get('.answer-limitations').text()
    expect(hintsText).not.toContain('部分工具只返回了部分结果')
    expect(hintsText).not.toContain('检索未覆盖全部相关消息')
    expect(hintsText).not.toContain('部分转发正文缺失')
    expect(hintsText).not.toContain('检索结果存在截断')
    expect(hintsText).not.toContain('尚不明确')
    expect(hintsText).toContain('检索命中 24 条消息（已读 10 条），回答引用 1 条消息')
    expect(hintsText).toContain('检索时间范围：')
    expect(hintsText).toContain('部分工具执行失败（TIMEOUT）')
    expect(hintsText).toContain('仅两位群友个人反馈')
    wrapper.unmount()

    const plain = assistantItem([])
    const plainWrapper = mount(AssistantTurn, { props: { item: plain, conversationId: null } })
    expect(plainWrapper.find('.answer-limitations').exists()).toBe(false)
    expect(plainWrapper.find('[aria-label="复制回答和命中的消息"]').exists()).toBe(false)
    plainWrapper.unmount()
  })

  it('copies answer with full hit messages (fetching canonical text only when truncated)', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(writeText)
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ messages: [{ index: 2, content: '完整长消息正文XYZ', truncated: false }] })),
    )
    vi.stubGlobal('fetch', fetchMock)

    const item = assistantItem([
      {
        index: 1,
        kind: 'message',
        evidence_ids: ['e1'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'Alice',
          timestamp_ms: 1_725_000_000_000,
          timezone: 'UTC',
          excerpt: '短消息原文',
          excerpt_truncated: false,
          source_message_id: 'm1',
          urls: [],
        },
      },
      {
        index: 2,
        kind: 'message',
        evidence_ids: ['e2'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'Bob',
          timestamp_ms: 1_725_000_060_000,
          timezone: 'UTC',
          excerpt: '截断摘录…',
          excerpt_truncated: true,
          source_message_id: 'm2',
          urls: [],
        },
      },
    ])
    item.answer = '结论一[[cite:1]]，结论二[[cite:2]]。'
    item.messageOrdinal = 3
    const wrapper = mount(AssistantTurn, {
      props: { item, conversationId: 'conv-1', question: '请总结一下' },
    })

    await wrapper.get('[aria-label="复制回答和命中的消息"]').trigger('click')
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(1))
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/conversations/conv-1/messages/3/sources/messages',
      { headers: { 'Content-Type': 'application/json' } },
    )
    const copiedText = writeText.mock.calls[0]![0] as string
    expect(copiedText).toContain('## 问题\n\n请总结一下')
    expect(copiedText).toContain('## 回答\n\n结论一[1]，结论二[2]。')
    expect(copiedText).toContain('## 命中的消息（共 2 条）')
    expect(copiedText).toContain('### [1] Alice · 技术群')
    expect(copiedText).toContain('短消息原文')
    expect(copiedText).toContain('### [2] Bob · 技术群')
    expect(copiedText).toContain('完整长消息正文XYZ')
    expect(wrapper.get('[aria-label="已复制回答和命中的消息"]').text()).toContain('已复制回答和消息')

    // 再次点击命中内存缓存，不重复请求后端。
    await wrapper.get('[aria-label="已复制回答和命中的消息"]').trigger('click')
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(2))
    expect(fetchMock).toHaveBeenCalledTimes(1)

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it('preserves block-level trailing source_indices when copying answer with hit messages', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(writeText)
    const item = assistantItem([
      {
        index: 1,
        kind: 'message',
        evidence_ids: ['e1'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'Alice',
          timestamp_ms: 1_725_000_000_000,
          timezone: 'UTC',
          excerpt: '消息一正文',
          excerpt_truncated: false,
          source_message_id: 'm1',
          urls: [],
        },
      },
      {
        index: 2,
        kind: 'message',
        evidence_ids: ['e2'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'Bob',
          timestamp_ms: 1_725_000_060_000,
          timezone: 'UTC',
          excerpt: '消息二正文',
          excerpt_truncated: false,
          source_message_id: 'm2',
          urls: [],
        },
      },
    ])
    item.answer = '第一段总结。\n\n第二段引用[[cite:2]]。'
    item.answerBlocks = [
      { block_id: 'b1', text: '第一段总结。', source_indices: [1] },
      { block_id: 'b2', text: '第二段引用[[cite:2]]。', source_indices: [1, 2] },
    ]
    const wrapper = mount(AssistantTurn, { props: { item, conversationId: 'conv-1' } })
    await wrapper.get('[aria-label="复制回答和命中的消息"]').trigger('click')
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(1))
    const copiedText = writeText.mock.calls[0]![0] as string
    expect(copiedText).toContain('第一段总结。\n（来源：[1]）')
    expect(copiedText).toContain('第二段引用[2]。\n（来源：[1]）')
    wrapper.unmount()
  })

  it('deduplicates search hits, ignores semantic chunk counts, handles paginated coverage, and shows search/multi-window ranges', () => {
    // 1. 语义搜索（chunk total_hits=2 vs 消息 hit_items=15）+ 多轮重复搜索（去重后 searchHitMessages=15）+ query 内时间窗
    const semanticItem = assistantItem([])
    semanticItem.searchHitMessages = 15
    semanticItem.blocks = [
      {
        kind: 'tool',
        toolCallId: 'tc-sem',
        toolName: 'semantic_search',
        status: 'completed',
        retrieval: {
          total_hits: 2,
          returned_messages: 15,
          query: {
            resolved_time_range: {
              resolved_start_timestamp: 1_724_900_000_000,
              resolved_end_timestamp: 1_725_000_000_000,
            },
          },
        },
      },
      {
        kind: 'tool',
        toolCallId: 'tc-lex',
        toolName: 'lexical_search',
        status: 'completed',
        retrieval: { total_hits: 10, returned_messages: 10 },
      },
    ]
    const semWrapper = mount(AssistantTurn, { props: { item: semanticItem, conversationId: null } })
    const semHints = semWrapper.get('.answer-limitations').text()
    expect(semHints).toContain('检索命中 15 条消息')
    expect(semHints).not.toContain('25')
    expect(semHints).toContain('检索时间范围：')
    semWrapper.unmount()

    // 2. 分页读完 120 条（20 + 100）：使用 Host 去重后 retrievalCoverage，显示命中 120 条而非已读 100 条；多窗口展示多个时间范围。
    const recentItem = assistantItem([])
    recentItem.blocks = [
      {
        kind: 'tool',
        toolCallId: 'tc-rec-1',
        toolName: 'get_recent_messages',
        status: 'completed',
        resultSummary: { total_items: 20, total_hits: 120, retrieved_count: 20 },
      },
      {
        kind: 'tool',
        toolCallId: 'tc-rec-2',
        toolName: 'get_recent_messages',
        status: 'completed',
        resultSummary: { total_items: 100, total_hits: 120, retrieved_count: 100 },
      },
    ]
    recentItem.retrievalCoverage = {
      status: 'complete',
      basis: 'canonical_store',
      unit: 'message',
      eligible_units: 120,
      covered_units: 120,
      retrieved_count: 120,
      has_more: false,
    }
    recentItem.retrievalWindows = [
      {
        resolved_time_range: { resolved_start_timestamp: 1_724_800_000_000, resolved_end_timestamp: 1_724_886_400_000 },
        retrieval_coverage: { eligible_units: 50, retrieved_count: 50 },
      },
      {
        resolved_time_range: { resolved_start_timestamp: 1_724_972_800_000, resolved_end_timestamp: 1_725_059_200_000 },
        retrieval_coverage: { eligible_units: 70, retrieved_count: 70 },
      },
    ]
    const recWrapper = mount(AssistantTurn, { props: { item: recentItem, conversationId: null } })
    const recHints = recWrapper.get('.answer-limitations').text()
    expect(recHints).toContain('命中 120 条消息')
    expect(recHints).not.toContain('已读 100 条')
    expect(recHints).toContain('；')
    recWrapper.unmount()

    // 3. 同一时间窗先探查（3901 条取 20）再用 min_chars 扫描（450 条全读）：不把 3901+450 累加为 4351；单侧时间窗（只有起点）也保留显示。
    const sameWindowFiltered = assistantItem([])
    sameWindowFiltered.retrievalWindows = [
      {
        resolved_time_range: { resolved_start_timestamp: 1_724_900_000_000, resolved_end_timestamp: null },
        retrieval_coverage: { eligible_units: 3901, retrieved_count: 20 },
      },
      {
        resolved_time_range: { resolved_start_timestamp: 1_724_900_000_000, resolved_end_timestamp: null },
        retrieval_coverage: { eligible_units: 450, retrieved_count: 450 },
      },
    ]
    const sameWinWrapper = mount(AssistantTurn, { props: { item: sameWindowFiltered, conversationId: null } })
    const sameWinHints = sameWinWrapper.get('.answer-limitations').text()
    expect(sameWinHints).toContain('时间窗内共 3901 条消息（已读 450 条）')
    expect(sameWinHints).not.toContain('4351')
    expect(sameWinHints).toContain('起')
    sameWinWrapper.unmount()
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

  it('linkifies verified web source URLs in rendered markdown answers', () => {
    const item = assistantItem([
      {
        index: 1,
        kind: 'web',
        evidence_ids: ['e1'],
        relations: ['supports'],
        title: 'Python 3.13 Release Notes',
        url: 'https://docs.python.org/3.13/whatsnew/3.13.html',
        urls: ['https://docs.python.org/3.13/whatsnew/3.13.html', 'https://docs.python.org/3.13/howto/free-threading-python.html'],
        site_name: 'docs.python.org',
        excerpt: 'Free threading and JIT',
      },
    ])
    item.answer = '详见 [Python 3.13](https://docs.python.org/3.13/whatsnew/3.13.html) 与 https://docs.python.org/3.13/howto/free-threading-python.html[[cite:1]]。'
    item.answerBlocks = [{ block_id: 'b1', text: item.answer, source_indices: [1] }]
    const wrapper = mount(AssistantTurn, {
      props: { item, conversationId: 'conv-web' },
    })
    const links = wrapper.findAll('.answer-blocks a')
    expect(links.map((a) => a.attributes('href'))).toEqual([
      'https://docs.python.org/3.13/whatsnew/3.13.html',
      'https://docs.python.org/3.13/howto/free-threading-python.html',
    ])
    wrapper.unmount()
  })

  it('renders verified message authors as speaker-mention pills in chat answers', () => {
    const item = assistantItem([
      {
        index: 1,
        kind: 'message',
        evidence_ids: ['e1'],
        relations: ['supports'],
        snapshot: {
          session_display: '技术群',
          author_display: 'Alice',
          timestamp_ms: 1_725_000_000_000,
          timezone: 'UTC',
          excerpt: '已实测稳定',
          excerpt_truncated: false,
          source_message_id: 'm1',
          urls: [],
        },
      },
    ])
    item.answer = '@Alice 反馈已实测稳定[[cite:1]]，发邮件到 hi@Alice.com 不高亮。'
    item.answerBlocks = [{ block_id: 'b1', text: item.answer, source_indices: [1] }]
    const wrapper = mount(AssistantTurn, {
      props: { item, conversationId: 'conv-spk' },
    })
    const pills = wrapper.findAll('.answer-blocks .speaker-mention')
    expect(pills).toHaveLength(1)
    expect(pills[0]!.text()).toBe('@Alice')
    wrapper.unmount()
  })
})
