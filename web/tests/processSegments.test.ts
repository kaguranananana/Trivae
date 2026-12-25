import { describe, expect, it } from 'vitest'
import { buildProcessSegments, formatProcessDuration, hasProcessSegmentError, isActiveProcessSegment } from '@/components/chat/processSegments'

interface Block {
  kind: string
  text?: string
  error?: boolean
}

const isFoldable = (block: Block) => block.kind !== 'error'
const hasError = (block: Block) => block.error === true

describe('buildProcessSegments timeline mode', () => {
  it('groups consecutive process blocks and splits on non-foldable blocks', () => {
    const blocks: Block[] = [
      { kind: 'narration' },
      { kind: 'thinking' },
      { kind: 'tool' },
      { kind: 'error', text: '失败' },
    ]
    const segments = buildProcessSegments(blocks, { isFoldable, mode: 'timeline' })
    expect(segments).toHaveLength(2)
    expect(segments[0]?.type).toBe('process')
    const processSegment = segments[0]
    if (processSegment?.type === 'process') expect(processSegment.blocks).toHaveLength(3)
    expect(segments[1]).toEqual({ type: 'visible', block: blocks[3] })
  })

  it('keeps process-only stream in one active group', () => {
    const blocks: Block[] = [{ kind: 'narration' }, { kind: 'thinking' }]
    const segments = buildProcessSegments(blocks, { isFoldable, mode: 'timeline' })
    expect(segments).toHaveLength(1)
    expect(isActiveProcessSegment(segments, 0, true)).toBe(true)
    expect(segments[0]).toBeDefined()
  })
})

describe('buildProcessSegments completed mode', () => {
  it('collapses foldable process blocks into one group while keeping non-foldable blocks visible', () => {
    const blocks: Block[] = [
      { kind: 'narration' },
      { kind: 'thinking' },
      { kind: 'error', text: '局部错误' },
      { kind: 'tool', error: true },
    ]
    const segments = buildProcessSegments(blocks, { isFoldable, mode: 'completed' })
    const processSegments = segments.filter((segment) => segment.type === 'process')
    expect(processSegments).toHaveLength(1)
    expect(processSegments[0]?.type === 'process' && processSegments[0].blocks).toHaveLength(3)
    expect(hasProcessSegmentError(processSegments[0], hasError)).toBe(true)
    const visible = segments.filter((segment) => segment.type === 'visible')
    expect(visible).toEqual([{ type: 'visible', block: blocks[2] }])
  })
})

describe('formatProcessDuration', () => {
  it('renders seconds and minutes', () => {
    expect(formatProcessDuration(3700)).toBe('4秒')
    expect(formatProcessDuration(125_000)).toBe('2分05秒')
  })
})
