import { computed, nextTick, ref, watch, type Ref } from 'vue'
import { onKeyStroke, useMediaQuery, useStorage, useTimeoutFn } from '@vueuse/core'
import { errorMessage } from '@/api/http'
import type { SourceInspectionTarget } from '@/types/contracts'
import type { SelectedSourceScope } from '@/utils/scope'

function parseSavedScope(raw: string): SelectedSourceScope {
  try {
    const parsed = JSON.parse(raw) as { kind?: unknown; sessionId?: unknown } | null
    if (!parsed || typeof parsed !== 'object') return null
    if (parsed.kind === 'all') return { kind: 'all' }
    if (parsed.kind === 'session' && typeof parsed.sessionId === 'string' && parsed.sessionId.trim()) {
      return { kind: 'session', sessionId: parsed.sessionId.trim() }
    }
  } catch {
    return null
  }
  return null
}

export function useAppShell(options: {
  getNavigationEl: () => HTMLElement | null
  focusSidebarClose: () => void
  focusSidebarToggle: () => void
  focusSourceClose: () => void
  unarchiveConversation: (conversationId: string) => Promise<void>
  navigationError: Ref<string>
}) {
  const savedScope = useStorage<SelectedSourceScope>('trivae:last-scope', null, undefined, {
    writeDefaults: false,
    serializer: {
      read: parseSavedScope,
      write: (value) => JSON.stringify(value),
    },
  })

  function saveLastScope(selection: SelectedSourceScope): void {
    if (selection !== null) savedScope.value = selection
  }

  const sidebarOpen = ref(false)
  const sidebarCollapsed = useStorage('trivae:sidebar-collapsed', false)
  const isMobile = useMediaQuery('(max-width: 760px)')
  const isNarrowSplit = useMediaQuery('(max-width: 960px)')
  const isMediumDesktop = useMediaQuery('(max-width: 1280px)')
  const activeSourcePanel = ref<SourceInspectionTarget | null>(null)

  const effectiveSidebarCollapsed = computed(
    () => sidebarCollapsed.value || (activeSourcePanel.value !== null && isMediumDesktop.value && !isMobile.value),
  )

  const archivedToast = ref<{ conversationId: string; title: string } | null>(null)
  const { start: startArchivedToastTimer, stop: stopArchivedToastTimer } = useTimeoutFn(
    () => {
      archivedToast.value = null
    },
    4000,
    { immediate: false },
  )

  function clearArchivedToast(): void {
    stopArchivedToastTimer()
    archivedToast.value = null
  }

  function showArchivedToast(payload: { conversationId: string; title: string }): void {
    clearArchivedToast()
    archivedToast.value = payload
    startArchivedToastTimer()
  }

  async function undoArchive(): Promise<void> {
    const toast = archivedToast.value
    if (!toast) return
    clearArchivedToast()
    try {
      await options.unarchiveConversation(toast.conversationId)
    } catch (error) {
      options.navigationError.value = errorMessage(error)
    }
  }

  function openSourcePanel(target: SourceInspectionTarget): void {
    if (target.selectedIndex === null && activeSourcePanel.value?.turnId === target.turnId) {
      closeSourcePanel(true)
      return
    }
    activeSourcePanel.value = {
      ...target,
      selectedIndex: target.selectedIndex ?? target.sources[0]?.index ?? null,
    }
    if (isNarrowSplit.value) {
      void nextTick(() => options.focusSourceClose())
    }
  }

  function selectSourceIndex(index: number): void {
    if (!activeSourcePanel.value) return
    activeSourcePanel.value = { ...activeSourcePanel.value, selectedIndex: index }
  }

  function closeSourcePanel(restoreFocus = true): void {
    const trigger = activeSourcePanel.value?.trigger
    activeSourcePanel.value = null
    if (restoreFocus && trigger && trigger.isConnected) {
      void nextTick(() => trigger.focus({ preventScroll: true }))
    }
  }

  function expandSidebar(): void {
    sidebarCollapsed.value = false
    if (isMobile.value) {
      sidebarOpen.value = !sidebarOpen.value
      return
    }
    if (isMediumDesktop.value && activeSourcePanel.value) {
      closeSourcePanel(false)
    }
    sidebarOpen.value = false
  }

  function closeSidebar(): void {
    sidebarOpen.value = false
    void nextTick(() => options.focusSidebarToggle())
  }

  function collapseSidebar(): void {
    if (!isMobile.value) sidebarCollapsed.value = true
    closeSidebar()
  }

  watch(sidebarOpen, async (open) => {
    if (open && isMobile.value) {
      await nextTick()
      options.focusSidebarClose()
    }
  })

  onKeyStroke('Tab', (event) => {
    if (!sidebarOpen.value || !isMobile.value) return
    const controls = Array.from(
      options.getNavigationEl()?.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled)') ?? [],
    )
    const current = controls.indexOf(document.activeElement as HTMLElement)
    const target = event.shiftKey ? current - 1 : current + 1
    if (target < 0 || target >= controls.length) {
      event.preventDefault()
      controls[event.shiftKey ? controls.length - 1 : 0]?.focus()
    }
  })

  return {
    savedScope,
    saveLastScope,
    sidebarOpen,
    isMobile,
    isNarrowSplit,
    effectiveSidebarCollapsed,
    activeSourcePanel,
    archivedToast,
    showArchivedToast,
    undoArchive,
    openSourcePanel,
    selectSourceIndex,
    closeSourcePanel,
    expandSidebar,
    closeSidebar,
    collapseSidebar,
  }
}
