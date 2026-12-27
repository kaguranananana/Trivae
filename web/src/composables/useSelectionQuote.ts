import { ref, type ComputedRef, type Ref } from 'vue'
import { useEventListener } from '@vueuse/core'
import type { AssistantItem } from '@/stores/chatProjection'
import type { FollowUpQuote } from '@/types/contracts'

export interface SelectionPopoverState {
  top: number
  left: number
  quote: FollowUpQuote
}

/** 划词引用追问浮层逻辑：根据 DOM Range 解析相交的段落或行内引用角标。 */
export function useSelectionQuote(options: {
  turnEl: Ref<HTMLElement | null>
  answerContainer: Ref<HTMLElement | null>
  enabled: ComputedRef<boolean>
  getItem: () => AssistantItem
  onQuote: (quote: FollowUpQuote) => void
}) {
  const selectionPopover = ref<SelectionPopoverState | null>(null)

  function extractIndicesFromRange(range: Range): number[] {
    const indices: number[] = []
    const container = options.answerContainer.value
    if (!container) return indices

    const addIndex = (idx: number): void => {
      if (Number.isInteger(idx) && idx > 0 && !indices.includes(idx)) indices.push(idx)
    }

    const collectBadgesIn = (root: HTMLElement): boolean => {
      let found = false
      for (const btn of root.querySelectorAll<HTMLButtonElement>('button[data-cite-index]')) {
        try {
          if (range.intersectsNode(btn)) {
            addIndex(Number(btn.dataset.citeIndex))
            found = true
          }
        } catch {
          // 某些 DOM 节点不可相交测试时忽略。
        }
      }
      return found
    }

    const item = options.getItem()
    const blocks = item.answerBlocks
    if (blocks?.length) {
      const blockMap = new Map(blocks.map((b) => [b.block_id, b.source_indices]))
      for (const blockEl of container.querySelectorAll<HTMLElement>('section.answer-block[data-block-id]')) {
        try {
          if (!range.intersectsNode(blockEl)) continue
        } catch {
          continue
        }
        if (!collectBadgesIn(blockEl)) {
          const bound = blockEl.dataset.blockId ? blockMap.get(blockEl.dataset.blockId) : undefined
          if (bound) bound.forEach(addIndex)
        }
      }
      return indices
    }

    if (collectBadgesIn(container)) return indices
    return item.sources.slice(0, 5).map((s) => s.index)
  }

  function updateSelectionPopover(): void {
    const container = options.answerContainer.value
    const turn = options.turnEl.value
    if (!options.enabled.value || !container || !turn) {
      selectionPopover.value = null
      return
    }
    const selection = window.getSelection()
    if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
      selectionPopover.value = null
      return
    }
    const range = selection.getRangeAt(0)
    if (!container.contains(range.commonAncestorContainer)) {
      selectionPopover.value = null
      return
    }
    const rawText = selection.toString().replace(/\s+/g, ' ').trim()
    if (rawText.length < 2) {
      selectionPopover.value = null
      return
    }
    const turnRect = turn.getBoundingClientRect()
    const rangeRect = range.getBoundingClientRect()
    if (rangeRect.width === 0 && rangeRect.height === 0) {
      selectionPopover.value = null
      return
    }
    const top = Math.max(0, rangeRect.top - turnRect.top - 40)
    const centerLeft = rangeRect.left - turnRect.left + rangeRect.width / 2
    const left = Math.max(64, Math.min(turnRect.width - 64, centerLeft))
    selectionPopover.value = {
      top,
      left,
      quote: {
        text: rawText.slice(0, 1200),
        sourceMessageOrdinal: options.getItem().messageOrdinal,
        sourceIndices: extractIndicesFromRange(range).slice(0, 10),
      },
    }
  }

  function triggerSelectionQuote(): void {
    const payload = selectionPopover.value?.quote
    if (!payload) return
    selectionPopover.value = null
    window.getSelection()?.removeAllRanges()
    options.onQuote(payload)
  }

  useEventListener(document, 'selectionchange', () => {
    if (!selectionPopover.value) return
    const selection = window.getSelection()
    if (!selection || selection.isCollapsed) selectionPopover.value = null
  })

  return {
    selectionPopover,
    updateSelectionPopover,
    triggerSelectionQuote,
  }
}
