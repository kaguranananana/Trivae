import type { AssistantItem } from '@/stores/chat'
import type { AnswerBlockDTO, SourceItem } from '@/types/contracts'
import { extractInlineCitationIndices, formatInlineCitationsForCopy } from '@/utils/markdown'

/** 已知协议状态的中文展示；原始字段仍保存在运行详情。 */
const limitationLabels: Record<string, string> = {
  insufficient_evidence: '可恢复文本中未命中，现有材料不足以判断完整范围。',
  calibration_aborted: '来源核验已中止，以上为核验前的草稿回答。',
}

/** 屏蔽日常阅读中无意义的防御性覆盖/转发提示（原始字段仍在运行详情 TraceFooter 中保留）。 */
const HIDDEN_DEFENSIVE_LIMITATIONS = new Set([
  'tool_result_partial',
  'retrieval_partial',
  'retrieval_truncated',
  'coverage:partial',
  'coverage:unknown',
  'coverage:none',
  'unexpanded_forward_content',
])

const SEARCH_TOOL_NAMES = new Set([
  'search_messages',
  'lexical_search',
  'semantic_search',
  'hybrid_search',
])

export function readableLimitations(values: readonly string[]): string[] {
  // 去重与过滤只发生在展示层，原始限制与其顺序仍留在回答对象与运行详情中。
  const readable: string[] = []
  for (const value of values) {
    if (HIDDEN_DEFENSIVE_LIMITATIONS.has(value)) continue
    if (value in limitationLabels) {
      readable.push(limitationLabels[value]!)
    } else if (value.startsWith('tool_error:')) {
      readable.push(`部分工具执行失败（${value.slice(11)}）。`)
    } else {
      readable.push(value)
    }
  }
  return [...new Set(readable)]
}

function finiteNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

export function formatDateTimeMinute(timestampMs: number): string {
  const date = new Date(timestampMs)
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`
}

export function formatDateTimeSecond(timestampMs: number): string {
  return new Date(timestampMs).toLocaleString('zh-CN', { hour12: false })
}

interface TimeRangeBounds {
  start: number | null
  end: number | null
}

function extractResolvedTimeRanges(
  item: Pick<AssistantItem, 'blocks' | 'resolvedTimeRange' | 'retrievalWindows'>,
): TimeRangeBounds[] {
  const candidates: Array<Record<string, unknown> | null | undefined> = [item.resolvedTimeRange]
  for (const win of item.retrievalWindows ?? []) {
    candidates.push(win.resolved_time_range)
  }
  for (const block of item.blocks) {
    if (block.kind !== 'tool') continue
    const retrievalQuery = block.retrieval?.['query']
    candidates.push(
      (block.retrieval?.['resolved_time_range'] as Record<string, unknown> | undefined) ?? null,
      retrievalQuery && typeof retrievalQuery === 'object'
        ? ((retrievalQuery as Record<string, unknown>)['resolved_time_range'] as Record<string, unknown> | undefined) ?? null
        : null,
      (block.resultProjection?.result?.['resolved_time_range' as keyof typeof block.resultProjection.result] as
        | Record<string, unknown>
        | undefined) ?? null,
    )
  }
  const seen = new Set<string>()
  const ranges: TimeRangeBounds[] = []
  for (const candidate of candidates) {
    if (!candidate || typeof candidate !== 'object') continue
    const start = finiteNumber(candidate['resolved_start_timestamp'])
    const end = finiteNumber(candidate['resolved_end_timestamp'])
    if (start === null && end === null) continue
    const key = `${start ?? ''}:${end ?? ''}`
    if (seen.has(key)) continue
    seen.add(key)
    ranges.push({ start, end })
  }
  return ranges
}

function formatSingleTimeRange(range: TimeRangeBounds): string {
  if (range.start !== null && range.end !== null) {
    return `${formatDateTimeMinute(range.start)} ~ ${formatDateTimeMinute(range.end)}`
  }
  if (range.start !== null) {
    return `${formatDateTimeMinute(range.start)} 起`
  }
  return `截至 ${formatDateTimeMinute(range.end!)}`
}

function formatTimeRangesHint(ranges: readonly TimeRangeBounds[]): string | null {
  if (ranges.length === 0) return null
  if (ranges.length <= 3) {
    return `检索时间范围：${ranges.map(formatSingleTimeRange).join('；')}`
  }
  const starts = ranges.map((r) => r.start).filter((v): v is number => v !== null)
  const ends = ranges.map((r) => r.end).filter((v): v is number => v !== null)
  if (starts.length > 0 && ends.length > 0 && ranges.every((r) => r.start !== null && r.end !== null)) {
    return `检索时间范围：涵盖 ${ranges.length} 个时间段（${formatDateTimeMinute(Math.min(...starts))} ~ ${formatDateTimeMinute(Math.max(...ends))}）`
  }
  return `检索时间范围：${ranges.slice(0, 3).map(formatSingleTimeRange).join('；')} 等 ${ranges.length} 个时间段`
}

/** 生成回答底部的精简阅读提示：命中/引用统计、时间范围与必要异常提示。 */
export function buildReadingHints(
  item: Pick<
    AssistantItem,
    'blocks' | 'sources' | 'limitations' | 'resolvedTimeRange' | 'retrievalCoverage' | 'retrievalWindows' | 'searchHitMessages'
  >,
): string[] {
  const hints: string[] = []
  const searchBlocks: Array<Extract<AssistantItem['blocks'][number], { kind: 'tool' }>> = []
  let hasRecentTool = false
  let recentWindowTotal: number | null = null
  let recentReadCount: number | null = null
  let maxCumulativeSearchHits: number | null =
    typeof item.searchHitMessages === 'number' && Number.isFinite(item.searchHitMessages)
      ? item.searchHitMessages
      : null

  for (const block of item.blocks) {
    if (block.kind !== 'tool') continue
    const name = block.toolName ?? ''
    if (SEARCH_TOOL_NAMES.has(name)) {
      searchBlocks.push(block)
      const cumulative = finiteNumber(block.resultProjection?.result?.cumulative_search_hit_messages)
      if (cumulative !== null) {
        maxCumulativeSearchHits =
          maxCumulativeSearchHits === null ? cumulative : Math.max(maxCumulativeSearchHits, cumulative)
      }
    } else if (name === 'get_recent_messages') {
      hasRecentTool = true
      const totalHits =
        finiteNumber(block.resultProjection?.result?.['total_hits' as keyof typeof block.resultProjection.result]) ??
        finiteNumber(block.resultSummary?.['total_hits']) ??
        finiteNumber(block.retrieval?.['total_hits'])
      const readCount =
        finiteNumber(block.resultProjection?.result?.['retrieved_count' as keyof typeof block.resultProjection.result]) ??
        finiteNumber(block.resultSummary?.['retrieved_count']) ??
        finiteNumber(block.resultSummary?.['total_items']) ??
        finiteNumber(block.resultProjection?.result?.total_items)
      if (totalHits !== null) {
        recentWindowTotal = recentWindowTotal === null ? totalHits : Math.max(recentWindowTotal, totalHits)
      }
      if (readCount !== null) {
        recentReadCount = recentReadCount === null ? readCount : Math.max(recentReadCount, readCount)
      }
    }
  }

  const totalSourceCount = item.sources.length
  const messageSourceCount = item.sources.filter((source) => source.kind === 'message').length
  const webSourceCount = item.sources.filter((source) => source.kind === 'web').length
  let citedSummary = ''
  if (totalSourceCount > 0) {
    if (messageSourceCount === totalSourceCount) {
      citedSummary = `回答引用 ${messageSourceCount} 条消息`
    } else if (webSourceCount === totalSourceCount) {
      citedSummary = `回答引用 ${webSourceCount} 条网页来源`
    } else if (messageSourceCount > 0 && webSourceCount > 0) {
      citedSummary = `回答引用 ${messageSourceCount} 条消息、${webSourceCount} 条网页来源`
    } else if (messageSourceCount > 0) {
      citedSummary = `回答引用 ${totalSourceCount} 条来源（含 ${messageSourceCount} 条消息）`
    } else {
      citedSummary = `回答引用 ${totalSourceCount} 条来源`
    }
  }

  let appendedCited = false
  if (searchBlocks.length > 0) {
    const suffix = citedSummary ? `，${citedSummary}` : ''
    if (maxCumulativeSearchHits !== null) {
      // 仅在单次非语义检索且存在总命中大于已读消息时展示总数 + 已读数；多轮或语义检索直接报按消息去重后的命中数。
      const singleBlock = searchBlocks.length === 1 ? searchBlocks[0]! : null
      const singleTotalHits =
        singleBlock && singleBlock.toolName !== 'semantic_search'
          ? (finiteNumber(singleBlock.retrieval?.['total_hits']) ?? finiteNumber(singleBlock.resultSummary?.['total_hits']))
          : null
      if (singleTotalHits !== null && singleTotalHits > maxCumulativeSearchHits && maxCumulativeSearchHits > 0) {
        hints.push(`检索命中 ${singleTotalHits} 条消息（已读 ${maxCumulativeSearchHits} 条）${suffix}`)
      } else {
        hints.push(`检索命中 ${maxCumulativeSearchHits} 条消息${suffix}`)
      }
      appendedCited = true
    } else if (searchBlocks.length === 1) {
      const b = searchBlocks[0]!
      const isSemantic = b.toolName === 'semantic_search'
      const returned =
        finiteNumber(b.resultProjection?.result?.hit_items) ??
        finiteNumber(b.resultSummary?.['hit_items']) ??
        finiteNumber(b.retrieval?.['returned_messages']) ??
        finiteNumber(b.resultSummary?.['total_items'])
      const totalHits = isSemantic
        ? null
        : (finiteNumber(b.retrieval?.['total_hits']) ?? finiteNumber(b.resultSummary?.['total_hits']))
      if (totalHits !== null && returned !== null && totalHits > returned && returned > 0) {
        hints.push(`检索命中 ${totalHits} 条消息（已读 ${returned} 条）${suffix}`)
      } else if (totalHits !== null) {
        hints.push(`检索命中 ${totalHits} 条消息${suffix}`)
      } else if (returned !== null) {
        hints.push(`检索命中 ${returned} 条消息${suffix}`)
      } else {
        hints.push(`检索命中 0 条消息${suffix}`)
      }
      appendedCited = true
    } else {
      let maxPerCall = 0
      for (const b of searchBlocks) {
        const isSemantic = b.toolName === 'semantic_search'
        const count =
          finiteNumber(b.resultProjection?.result?.hit_items) ??
          finiteNumber(b.resultSummary?.['hit_items']) ??
          finiteNumber(b.retrieval?.['returned_messages']) ??
          (isSemantic ? null : finiteNumber(b.retrieval?.['total_hits'])) ??
          finiteNumber(b.resultSummary?.['total_items']) ??
          0
        if (count > maxPerCall) maxPerCall = count
      }
      hints.push(maxPerCall > 0 ? `检索命中至少 ${maxPerCall} 条消息${suffix}` : `检索命中 0 条消息${suffix}`)
      appendedCited = true
    }
  }

  // 优先使用 Host 按窗口/分页去重后的 retrievalCoverage / retrievalWindows，避免把多页合并当成部分读取。
  let recentEligible: number | null = null
  let recentRetrieved: number | null = null
  if (item.retrievalCoverage) {
    recentEligible = finiteNumber(item.retrievalCoverage['eligible_units'])
    recentRetrieved = finiteNumber(item.retrievalCoverage['retrieved_count'])
  } else if (item.retrievalWindows?.length) {
    // 同一时间范围可能存在不同筛选条件的窗口（如全窗探查 + min_chars 扫描），按时间边界去重取最大值后再跨窗汇总。
    const byRange = new Map<string, { eligible: number; retrieved: number }>()
    for (const win of item.retrievalWindows) {
      const cov = win.retrieval_coverage
      if (!cov) continue
      const eligible = finiteNumber(cov['eligible_units'])
      const retrieved = finiteNumber(cov['retrieved_count'])
      if (eligible === null || retrieved === null) continue
      const tr = win.resolved_time_range
      const start = tr ? finiteNumber(tr['resolved_start_timestamp']) : null
      const end = tr ? finiteNumber(tr['resolved_end_timestamp']) : null
      const key = `${start ?? ''}:${end ?? ''}`
      const prev = byRange.get(key)
      if (!prev) {
        byRange.set(key, { eligible, retrieved })
      } else {
        prev.eligible = Math.max(prev.eligible, eligible)
        prev.retrieved = Math.max(prev.retrieved, retrieved)
      }
    }
    if (byRange.size > 0) {
      let eligibleSum = 0
      let retrievedSum = 0
      for (const bucket of byRange.values()) {
        eligibleSum += bucket.eligible
        retrievedSum += bucket.retrieved
      }
      recentEligible = eligibleSum
      recentRetrieved = retrievedSum
    }
  } else if (hasRecentTool) {
    recentEligible = recentWindowTotal
    recentRetrieved = recentReadCount
  }

  if (recentEligible !== null || recentRetrieved !== null) {
    const suffix = !appendedCited && citedSummary ? `，${citedSummary}` : ''
    if (recentEligible !== null && recentEligible > 0) {
      hints.push(
        recentRetrieved !== null && recentRetrieved > 0 && recentEligible !== recentRetrieved
          ? `时间窗内共 ${recentEligible} 条消息（已读 ${recentRetrieved} 条）${suffix}`
          : `命中 ${recentEligible} 条消息${suffix}`,
      )
      appendedCited = true
    } else if (recentRetrieved !== null && recentRetrieved > 0) {
      hints.push(`读取 ${recentRetrieved} 条消息${suffix}`)
      appendedCited = true
    }
  }
  if (!appendedCited && citedSummary) {
    hints.push(citedSummary)
  }

  const timeRangeHint = formatTimeRangesHint(extractResolvedTimeRanges(item))
  if (timeRangeHint) {
    hints.push(timeRangeHint)
  }

  hints.push(...readableLimitations(item.limitations))
  return [...new Set(hints)]
}

export interface CopyableSourceContent {
  content: string
  truncated: boolean
}

export function formatAnswerAndSourcesForCopy(options: {
  answer: string
  sources: readonly SourceItem[]
  answerBlocks?: readonly AnswerBlockDTO[]
  fullContentsByIndex?: ReadonlyMap<number, CopyableSourceContent>
  question?: string | null
}): string {
  const parts: string[] = []
  const cleanQuestion = options.question?.trim()
  if (cleanQuestion) {
    parts.push(`## 问题\n\n${cleanQuestion}`)
  }
  const cleanAnswer = options.answerBlocks?.length
    ? options.answerBlocks
        .map((block) => {
          const inlineCited = extractInlineCitationIndices(block.text)
          const trailing =
            inlineCited.size > 0
              ? block.source_indices.filter((idx) => !inlineCited.has(idx))
              : block.source_indices
          const body = formatInlineCitationsForCopy(block.text.trim())
          return trailing.length > 0 ? `${body}\n（来源：${trailing.map((idx) => `[${idx}]`).join(' ')}）` : body
        })
        .join('\n\n')
    : formatInlineCitationsForCopy(options.answer.trim())
  parts.push(`## 回答\n\n${cleanAnswer}`)

  if (options.sources.length > 0) {
    const sourceBlocks: string[] = []
    for (const source of options.sources) {
      if (source.kind === 'message') {
        const snapshot = source.snapshot
        const author = snapshot?.author_display || '未知发送者'
        const session = snapshot?.session_display || ''
        const time = snapshot ? formatDateTimeSecond(snapshot.timestamp_ms) : ''
        const forward = snapshot?.forward
        const forwardSuffix = forward
          ? forward.original_timestamp !== null
            ? `（转发于 ${time}，原消息时间 ${formatDateTimeSecond(forward.original_timestamp)}）`
            : '（转发消息）'
          : ''
        const meta = [author, session, forward ? '' : time].filter(Boolean).join(' · ')
        const resolved = options.fullContentsByIndex?.get(source.index)
        const body = resolved?.content ?? snapshot?.excerpt ?? '（消息正文不可用）'
        const isTruncated = resolved ? resolved.truncated : Boolean(snapshot?.excerpt_truncated)
        const truncatedNote = isTruncated ? '\n（注：原消息较长，以上为截断摘录）' : ''
        sourceBlocks.push(`### [${source.index}] ${meta}${forwardSuffix}\n${body}${truncatedNote}`)
      } else if (source.kind === 'web') {
        const title = source.title || source.site_name || source.url || '外部网页'
        const link = source.url ? `\n${source.url}` : ''
        const excerpt = source.excerpt ? `\n${source.excerpt}` : ''
        sourceBlocks.push(`### [${source.index}] 网页 · ${title}${link}${excerpt}`)
      } else if (source.kind === 'structured') {
        const locator = [source.locator_kind, source.locator].filter(Boolean).join(':') || 'structured'
        sourceBlocks.push(`### [${source.index}] 结构化结果 · ${locator}\n${JSON.stringify(source.value ?? null)}`)
      } else {
        sourceBlocks.push(`### [${source.index}] 来源不可用`)
      }
    }
    parts.push(`## 命中的消息（共 ${options.sources.length} 条）\n\n${sourceBlocks.join('\n\n')}`)
  }

  return parts.join('\n\n')
}

const toolLabels: Record<string, string> = {
  lexical_search: '搜索关键词', semantic_search: '查找相关讨论', hybrid_search: '混合检索', search_messages: '搜索消息',
  get_recent_messages: '读取近期消息', get_message_context: '查看消息上下文',
  get_schema: '查看数据结构', find_members: '查找群成员', execute_sql: '统计与查询', run_sql: '统计与查询',
  search_memory: '检索长期记忆', web_search: '联网搜索', web_fetch: '读取网页',
}

export function toolLabel(name: string): string {
  // 未知工具名称保留，避免给新协议编造含义。
  return toolLabels[name] ?? name
}
