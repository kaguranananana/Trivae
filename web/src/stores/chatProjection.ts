import type {
  AnswerBlockDTO,
  FollowUpQuoteRequestDTO,
  ProcessProjection,
  RetrievalWindowDTO,
  SourceItem,
  StreamEnvelope,
  StreamEvent,
  ToolResultProjection,
} from '@/types/contracts'

export type ProcessBlock =
  | {
      kind: 'thinking'
      text: string
      visibility?: string | null
      running: boolean
      startedAt: number
      durationMs?: number | null
      textTruncated?: boolean
    }
  | {
      kind: 'tool'
      toolCallId: string
      toolName?: string | null
      arguments?: Record<string, unknown> | null
      status: 'running' | 'completed' | 'failed'
      resultSummary?: Record<string, unknown> | null
      resultProjection?: ToolResultProjection | null
      retrieval?: Record<string, unknown> | null
      errorCode?: string | null
      durationMs?: number | null
    }
  | { kind: 'error'; code?: string | null; message?: string | null }
  | { kind: 'narration'; text: string }

export interface UserItem {
  id: string
  role: 'user'
  content: string
  createdAt: number
  quote?: FollowUpQuoteRequestDTO
}

export interface AssistantItem {
  id: string
  role: 'assistant'
  answer: string
  blocks: ProcessBlock[]
  status: 'running' | 'completed' | 'failed' | 'aborted' | 'error'
  sources: SourceItem[]
  limitations: string[]
  traceId: string | null
  startedAt: number
  durationMs?: number | null
  // 正式引用绑定随历史和终态投影传入；运行中正文保持原有流式体验。
  answerBlocks?: AnswerBlockDTO[]
  resolvedTimeRange?: Record<string, unknown> | null
  retrievalCoverage?: Record<string, unknown> | null
  retrievalWindows?: RetrievalWindowDTO[]
  searchHitMessages?: number | null
  messageOrdinal?: number
}

export type ChatItem = UserItem | AssistantItem

export function lastBlock(
  assistant: AssistantItem,
  kind: 'thinking',
): Extract<ProcessBlock, { kind: 'thinking' }> | undefined {
  for (let index = assistant.blocks.length - 1; index >= 0; index -= 1) {
    const block: ProcessBlock | undefined = assistant.blocks[index]
    if (block && block.kind === kind) return block
  }
  return undefined
}

export function findToolBlock(
  assistant: AssistantItem,
  toolCallId: string,
): Extract<ProcessBlock, { kind: 'tool' }> | undefined {
  for (let index = assistant.blocks.length - 1; index >= 0; index -= 1) {
    const block: ProcessBlock | undefined = assistant.blocks[index]
    if (block && block.kind === 'tool' && block.toolCallId === toolCallId) return block
  }
  return undefined
}

export function lastErrorBlock(
  assistant: AssistantItem,
): Extract<ProcessBlock, { kind: 'error' }> | undefined {
  for (let index = assistant.blocks.length - 1; index >= 0; index -= 1) {
    const block: ProcessBlock | undefined = assistant.blocks[index]
    if (block?.kind === 'error') return block
  }
  return undefined
}

/** 把持久化 message（含 process projection / sources）还原为可渲染的历史 turn。 */
export function replayAssistantItem(message: {
  message_id: string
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
  ordinal?: number
}): AssistantItem {
  const blocks: ProcessBlock[] = []
  const projection = message.process_projection
  if (projection) {
    for (const step of projection.steps ?? []) {
      if (step.kind === 'thinking') {
        blocks.push({
          kind: 'thinking',
          text: step.text ?? '',
          visibility: step.visibility ?? null,
          running: false,
          startedAt: 0,
          textTruncated: step.text_truncated,
        })
      } else if (step.kind === 'tool') {
        const restoredSummary: Record<string, unknown> = {}
        if (step.result_status) restoredSummary['status'] = step.result_status
        if (step.total_items !== undefined && step.total_items !== null) restoredSummary['total_items'] = step.total_items
        if (step.hit_items !== undefined && step.hit_items !== null) restoredSummary['hit_items'] = step.hit_items
        if (step.total_hits !== undefined && step.total_hits !== null) restoredSummary['total_hits'] = step.total_hits
        if (step.retrieved_count !== undefined && step.retrieved_count !== null) restoredSummary['retrieved_count'] = step.retrieved_count
        if (step.item_kind) restoredSummary['item_kind'] = step.item_kind
        if (step.limitations?.length) restoredSummary['limitations'] = step.limitations
        blocks.push({
          kind: 'tool',
          toolCallId: step.tool_call_id ?? '',
          toolName: step.tool_name ?? null,
          arguments: step.arguments ?? null,
          status: step.status === 'failed' ? 'failed' : 'completed',
          resultSummary: Object.keys(restoredSummary).length > 0 ? restoredSummary : null,
          retrieval: step.retrieval ?? null,
          errorCode: step.error_code ?? null,
          durationMs: step.duration_ms ?? null,
        })
      }
    }
    if (projection.error) {
      blocks.push({
        kind: 'error',
        code: (projection.error.code as string) ?? null,
        message: (projection.error.message as string) ?? null,
      })
    }
  }
  const status = (projection?.status as AssistantItem['status'] | null) ?? 'completed'
  return {
    id: message.message_id,
    role: 'assistant',
    answer: message.content,
    blocks,
    status: status === 'running' ? 'completed' : status,
    sources: message.sources ?? [],
    limitations: message.limitations ?? [],
    traceId: message.trace_id,
    startedAt: Date.parse(message.created_at),
    answerBlocks: message.answer_blocks,
    resolvedTimeRange: message.resolved_time_range ?? null,
    retrievalCoverage: message.retrieval_coverage ?? null,
    retrievalWindows: message.retrieval_windows,
    searchHitMessages: projection?.search_hit_messages ?? null,
    messageOrdinal: message.ordinal,
  }
}

/** 将 UI-neutral QueryStreamEvent 应用到 running turn；只投影真实发生的过程。 */
export function applyStreamEvent(assistant: AssistantItem, event: StreamEvent): void {
  if (event.type === 'stream.started' || event.type === 'stream.end') return
  switch (event.type) {
    case 'query.started':
    case 'usage.updated':
      break
    case 'thinking.started':
      assistant.blocks.push({
        kind: 'thinking',
        text: '',
        visibility: null,
        running: true,
        startedAt: Date.now(),
      })
      break
    case 'thinking.completed': {
      const block = lastBlock(assistant, 'thinking')
      if (block && block.running) {
        block.running = false
        block.durationMs = Date.now() - block.startedAt
      }
      break
    }
    case 'tool.started':
      assistant.blocks.push({
        kind: 'tool',
        toolCallId: event.tool_call_id ?? '',
        toolName: event.tool_name ?? null,
        arguments: event.arguments ?? null,
        status: 'running',
      })
      break
    case 'tool.completed':
    case 'tool.failed': {
      // tool_call_id 精确匹配；同名工具并行调用也能区分。
      const block = findToolBlock(assistant, event.tool_call_id ?? '')
      if (!block) break
      block.status = event.type === 'tool.failed' ? 'failed' : 'completed'
      // runtime 与 normalized 两个事实来源各带一部分投影；只做 additive 合并，不用空值覆盖。
      if (event.result_summary) {
        block.resultSummary = { ...(block.resultSummary ?? {}), ...event.result_summary }
      }
      if (event.result_projection) {
        block.resultProjection = event.result_projection
        const cumulative = event.result_projection.result?.cumulative_search_hit_messages
        if (typeof cumulative === 'number' && Number.isFinite(cumulative)) {
          assistant.searchHitMessages = cumulative
        }
      }
      if (event.error_code) block.errorCode = event.error_code
      if (event.duration_ms !== null && event.duration_ms !== undefined) block.durationMs = event.duration_ms
      break
    }
    case 'retrieval.completed': {
      // retrieval.parent_operation_id == tool.tool_call_id 才归入 tool；无 parent 独立展示。
      const parentId = event.parent_operation_id
      const block = parentId ? findToolBlock(assistant, parentId) : undefined
      const stats: Record<string, unknown> = { ...(event.result_summary ?? {}) }
      if (event.duration_ms !== undefined) stats['duration_ms'] = event.duration_ms
      if (block) block.retrieval = { ...(block.retrieval ?? {}), ...stats }
      else {
        assistant.blocks.push({
          kind: 'tool',
          toolCallId: 'retrieval',
          toolName: 'retrieval',
          status: 'completed',
          retrieval: stats,
        })
      }
      break
    }
    case 'answer.superseded':
      // Tool 边界确认先前的 provisional 正文只是叙述：降级为过程文本块，answer 等待最终回合。
      if (assistant.answer) {
        assistant.blocks.push({ kind: 'narration', text: assistant.answer })
        assistant.answer = ''
      }
      break
    case 'answer.completed':
      // finalizer 权威文本覆盖流式累积（修正 parser/finalizer 差异）。
      if (event.content) assistant.answer = event.content
      break
    case 'query.failed':
    case 'query.aborted':
      assistant.status = event.type === 'query.failed' ? 'failed' : 'aborted'
      assistant.blocks.push({
        kind: 'error',
        code: event.error_code ?? null,
        message: event.error_message ?? null,
      })
      break
    default:
      break
  }
}

/** 将权威终态 stream.end 投影到目标 assistant turn。 */
export function applyStreamEnd(assistant: AssistantItem, envelope: StreamEnvelope): void {
  assistant.sources = envelope.sources ?? assistant.sources
  assistant.answerBlocks = envelope.answer_blocks
  assistant.limitations = envelope.limitations ?? assistant.limitations
  if (envelope.resolved_time_range !== undefined) {
    assistant.resolvedTimeRange = envelope.resolved_time_range
  }
  if (envelope.retrieval_coverage !== undefined) {
    assistant.retrievalCoverage = envelope.retrieval_coverage
  }
  if (envelope.retrieval_windows !== undefined) {
    assistant.retrievalWindows = envelope.retrieval_windows
  }
  assistant.traceId = envelope.trace_id ?? assistant.traceId
  if (typeof envelope.message_ordinal === 'number') {
    assistant.messageOrdinal = envelope.message_ordinal
  }
  assistant.status =
    envelope.status === 'completed'
      ? 'completed'
      : envelope.status === 'aborted'
        ? 'aborted'
        : envelope.status === 'failed'
          ? 'failed'
          : 'error'
  if (envelope.status === 'failed' || envelope.status === 'aborted' || envelope.status === 'error') {
    const terminalError = lastErrorBlock(assistant)
    if (terminalError) {
      // stream.end 的错误字段是权威终态；缺失字段不擦除 live event 已记录的诊断。
      terminalError.code = envelope.error_code ?? terminalError.code
      terminalError.message = envelope.error_message ?? terminalError.message
    } else {
      assistant.blocks.push({
        kind: 'error',
        code: envelope.error_code ?? null,
        message: envelope.error_message ?? null,
      })
    }
  }
}
