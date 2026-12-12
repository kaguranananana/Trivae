<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useChatStore, type ChatItem } from '@/stores/chat'
import { useConversationsStore } from '@/stores/conversations'
import { useScopeStore } from '@/stores/scope'
import { onKeyStroke, useMediaQuery, useStorage, useEventListener } from '@vueuse/core'
import AssistantTurn from '@/components/chat/AssistantTurn.vue'
import AdminConsole from '@/components/admin/AdminConsole.vue'
import SourceSidePanel from '@/components/chat/SourceSidePanel.vue'
import ChatComposer from '@/components/composer/ChatComposer.vue'
import ConversationSidebar from '@/components/sidebar/ConversationSidebar.vue'
import ScopeSwitcher from '@/components/sidebar/ScopeSwitcher.vue'
import SystemStatusBar from '@/components/sidebar/SystemStatusBar.vue'
import { useFollowTail } from '@/composables/useFollowTail'
import type { AdminTabId } from '@/types/admin'
import type { FollowUpQuote, FollowUpQuoteRequestDTO, SourceInspectionTarget, SystemStatusDTO } from '@/types/contracts'
import { splitQuotedUserMessage } from '@/utils/markdown'
import { describeScope, navigationSelectionsEqual, type SelectedSourceScope } from '@/utils/scope'
import {
  isAdminUrl,
  readConversationIdFromUrl,
  readScopeFromUrl,
  writeAdminUrl,
  writeConversationIdToUrl,
  writeNavigationToUrl,
} from '@/utils/url'

const LAST_SCOPE_STORAGE_KEY = 'trivae:last-scope'

function readSavedScope(): SelectedSourceScope {
  try {
    const raw = window.localStorage.getItem(LAST_SCOPE_STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as unknown
    if (typeof parsed !== 'object' || parsed === null) return null
    const candidate = parsed as { kind?: unknown; sessionId?: unknown }
    if (candidate.kind === 'all') return { kind: 'all' }
    if (candidate.kind === 'session' && typeof candidate.sessionId === 'string' && candidate.sessionId.trim()) {
      return { kind: 'session', sessionId: candidate.sessionId.trim() }
    }
  } catch {
    // 忽略损坏的本地缓存，回退默认范围。
  }
  return null
}

function saveLastScope(selection: SelectedSourceScope): void {
  try {
    if (selection === null) return
    window.localStorage.setItem(LAST_SCOPE_STORAGE_KEY, JSON.stringify(selection))
  } catch {
    // 本地存储不可用时静默忽略。
  }
}

const chat = useChatStore()
const conversationsStore = useConversationsStore()
const scopeStore = useScopeStore()
const { currentBuffer } = storeToRefs(chat)
const { selectedSourceScope } = storeToRefs(scopeStore)

const scrollContainer = ref<HTMLElement | null>(null)
const { following, scrollToBottom, onContentMutated } = useFollowTail(scrollContainer, currentBuffer)

watch(() => currentBuffer.value?.renderTick, () => onContentMutated(), { flush: 'post' })

const readinessText = ref('')
const navigationError = ref('')
const sidebarOpen = ref(false)
const sidebarCollapsed = useStorage('trivae:sidebar-collapsed', false)
let navigationGeneration = 0
const isMobile = useMediaQuery('(max-width: 760px)')
const isNarrowSplit = useMediaQuery('(max-width: 960px)')
const isMediumDesktop = useMediaQuery('(max-width: 1280px)')
const activeSourcePanel = ref<SourceInspectionTarget | null>(null)
const sourceSidePanel = ref<InstanceType<typeof SourceSidePanel> | null>(null)
const navigation = ref<HTMLElement | null>(null)
const sidebarClose = ref<HTMLButtonElement | null>(null)
const sidebarToggle = ref<HTMLButtonElement | null>(null)
const composer = ref<InstanceType<typeof ChatComposer> | null>(null)
const systemStatusBar = ref<InstanceType<typeof SystemStatusBar> | null>(null)
const systemStatus = ref<SystemStatusDTO | null>(null)
const isAdminMode = ref(isAdminUrl())
const chatMounted = ref(!isAdminMode.value)

function enterAdminConsole(): void {
  navigationGeneration += 1
  chat.cancelPendingOpen()
  sidebarOpen.value = false
  closeSourcePanel(false)
  isAdminMode.value = true
}

function openAdminConsole(tab: AdminTabId = 'overview'): void {
  writeAdminUrl(tab)
  enterAdminConsole()
}

async function exitAdminConsole(sessionId?: string): Promise<void> {
  if (sessionId) {
    const selection = { kind: 'session', sessionId } as const
    saveLastScope(selection)
    writeNavigationToUrl(null, selection)
    await returnToChat()
    return
  }
  writeNavigationToUrl(currentBuffer.value?.conversationId ?? null, selectedSourceScope.value)
  await returnToChat()
}

async function returnToChat() {
  const wasMounted = chatMounted.value
  chatMounted.value = true
  isAdminMode.value = false
  if (wasMounted) void systemStatusBar.value?.refreshStatus({ silent: true })
  await scopeStore.load()
  if (isAdminMode.value) return
  if (scopeStore.catalogError) readinessText.value = `聊天范围加载失败：${scopeStore.catalogError}`
  const current = currentBuffer.value
  if (current && (current.conversationId
    ? current.conversationId === readConversationIdFromUrl()
    : !readConversationIdFromUrl() && navigationSelectionsEqual(readScopeFromUrl() ?? resolveDefaultSelection(), selectedSourceScope.value)
  )) return
  await restoreUrl(true)
}

const onebotOfflineAlert = computed(() => {
  const state = systemStatus.value?.onebot.status
  return state === 'offline' || state === 'unreachable'
})

function openSystemStatusPanel(): void {
  systemStatusBar.value?.openPanel()
}

const archivedToast = ref<{ conversationId: string; title: string } | null>(null)
let archivedToastTimer: ReturnType<typeof setTimeout> | null = null

function clearArchivedToast(): void {
  if (archivedToastTimer !== null) {
    clearTimeout(archivedToastTimer)
    archivedToastTimer = null
  }
  archivedToast.value = null
}

function showArchivedToast(payload: { conversationId: string; title: string }): void {
  clearArchivedToast()
  archivedToast.value = payload
  archivedToastTimer = setTimeout(() => {
    archivedToast.value = null
    archivedToastTimer = null
  }, 4000)
}

async function undoArchive(): Promise<void> {
  const toast = archivedToast.value
  if (!toast) return
  clearArchivedToast()
  try {
    await conversationsStore.setArchived(toast.conversationId, false)
  } catch (error) {
    navigationError.value = error instanceof Error ? error.message : String(error)
  }
}

onBeforeUnmount(() => clearArchivedToast())

function precedingQuestion(items: readonly ChatItem[] | undefined, index: number): string | null {
  const prev = items?.[index - 1]
  return prev?.role === 'user' ? prev.content : null
}

/** 视口较窄的桌面屏幕打开右侧来源分栏时，自动临时收起左侧导航，不覆盖用户偏好。 */
const effectiveSidebarCollapsed = computed(
  () => sidebarCollapsed.value || (activeSourcePanel.value !== null && isMediumDesktop.value && !isMobile.value),
)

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
    void nextTick(() => sourceSidePanel.value?.focusClose())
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

function handleQuoteFollowUp(quote: FollowUpQuote): void {
  if (!composerEnabled.value) return
  composer.value?.setQuote(quote)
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

const suggestions = [
  {
    title: '近 24 小时有价值的讨论',
    query: '总结最近 24 小时群里最有价值的讨论，按话题整理关键结论，并标注原消息来源。',
  },
  {
    title: '最近一周的精华讨论',
    query: '梳理最近一周群里最有价值的讨论和干货，按主题归纳，并附上原消息来源。',
  },
  {
    title: '近期分享的资源与链接',
    query: '整理最近一周群里分享过哪些有价值的资源、文章、工具或链接，简要说明用途并标注来源。',
  },
]

/** 快捷提问只填入草稿，方便微调时间范围后再发送。 */
function fillSuggestion(query: string): void {
  composer.value?.setDraft(query)
}

async function focusComposer(): Promise<void> {
  sidebarOpen.value = false
  await nextTick()
  if (!isMobile.value) composer.value?.focus()
}

watch(sidebarOpen, async (open) => {
  if (open && isMobile.value) {
    await nextTick()
    sidebarClose.value?.focus()
  }
})

function collapseSidebar(): void {
  if (!isMobile.value) sidebarCollapsed.value = true
  closeSidebar()
}

function closeSidebar(): void {
  sidebarOpen.value = false
  void nextTick(() => sidebarToggle.value?.focus())
}

onKeyStroke('Tab', (event) => {
  if (!sidebarOpen.value || !isMobile.value) return
  const controls = Array.from(navigation.value?.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled)') ?? [])
  const current = controls.indexOf(document.activeElement as HTMLElement)
  const target = event.shiftKey ? current - 1 : current + 1
  if (target < 0 || target >= controls.length) {
    event.preventDefault()
    controls[event.shiftKey ? controls.length - 1 : 0]?.focus()
  }
})

const currentScopeDisplay = computed(() => {
  if (currentBuffer.value) return describeScope(currentBuffer.value.scope, scopeStore.sessions)
  if (selectedSourceScope.value === null) return { label: '未选择范围', title: '未选择范围' }
  return describeScope(scopeStore.scope, scopeStore.sessions)
})

const composerEnabled = computed(() => currentBuffer.value?.scope != null)

const isCenteredEmpty = computed(
  () => currentBuffer.value !== null && currentBuffer.value.items.length === 0 && currentBuffer.value.scope !== null,
)

const activeCalibrating = computed(
  () =>
    chat.activeStreamRequestId !== null &&
    (currentBuffer.value?.items.some((item) => item.role === 'assistant' && item.status === 'running' && item.calibrating) ?? false),
)

/** 解析默认范围：优先上次记住的合法范围，否则落回「全部群聊」。 */
function resolveDefaultSelection(): SelectedSourceScope {
  if (!scopeStore.catalogLoaded) return null
  const saved = readSavedScope()
  if (saved?.kind === 'session') {
    const exists = scopeStore.sessions.some((s) => s.session_id === saved.sessionId)
    if (exists) return saved
  }
  return { kind: 'all' }
}

async function restoreUrl(allowDefault = false): Promise<void> {
  if (isAdminMode.value) return
  const conversationId = readConversationIdFromUrl()
  if (conversationId) {
    await handleOpen(conversationId, true)
    return
  }
  const generation = ++navigationGeneration
  navigationError.value = ''
  closeSourcePanel(false)
  try {
    chat.clearDisplayed()
    let selection = readScopeFromUrl()
    if (selection === null && allowDefault) {
      selection = resolveDefaultSelection()
    }
    scopeStore.select(selection)
    const scope = scopeStore.scope
    if (scope) chat.newChat(scope)
    await conversationsStore.refresh(selection)
  } catch (error) {
    if (generation === navigationGeneration) navigationError.value = error instanceof Error ? error.message : String(error)
  }
}

onMounted(async () => {
  isAdminMode.value = isAdminUrl()
  if (isAdminMode.value) return
  await scopeStore.load()
  if (scopeStore.catalogError) readinessText.value = `聊天范围加载失败：${scopeStore.catalogError}`
  await restoreUrl(true)
})
useEventListener(window, 'popstate', () => {
  const adminNow = isAdminUrl()
  if (adminNow) enterAdminConsole()
  else if (isAdminMode.value) void returnToChat()
  else {
    void (async () => {
      if (!scopeStore.catalogLoaded) await scopeStore.load()
      await restoreUrl(true)
    })()
  }
})

onKeyStroke('Escape', (event) => {
  if (isAdminMode.value || event.defaultPrevented || (event.target as HTMLElement)?.closest('dialog')) return
  if (activeSourcePanel.value) closeSourcePanel(true)
  else if (sidebarOpen.value) closeSidebar()
  else if (chat.activeStreamRequestId) void chat.stopCurrent()
})

async function handleSend(query: string, accepted: () => void, quote?: FollowUpQuoteRequestDTO): Promise<void> {
  if (chat.busy || chat.activeStreamRequestId) return
  await chat.send(
    query,
    scopeStore.scope,
    (summary) => {
      if (summary && !conversationsStore.query.trim() && !conversationsStore.showArchived) {
        conversationsStore.upsertSummary(summary)
        return
      }
      void conversationsStore.refresh(scopeStore.selectedSourceScope).catch((error: unknown) => {
        navigationError.value = error instanceof Error ? error.message : String(error)
      })
    },
    (conversationId) => {
      if (!isAdminMode.value && chat.currentBuffer?.conversationId === conversationId) writeConversationIdToUrl(conversationId)
    },
    accepted,
    quote,
  )
}

function handleRetry(assistantId: string): void {
  const items = currentBuffer.value?.items ?? []
  const idx = items.findIndex((item) => item.id === assistantId)
  for (let i = idx - 1; i >= 0; i -= 1) {
    const prev = items[i]
    if (prev && prev.role === 'user') {
      void handleSend(prev.content, () => {}, prev.quote)
      return
    }
  }
}

function dismissError(): void {
  readinessText.value = ''
  navigationError.value = ''
  chat.sendingError = null
}

async function handleScopeSelect(selection: SelectedSourceScope): Promise<void> {
  saveLastScope(selection)
  if (navigationSelectionsEqual(selectedSourceScope.value, selection) && !conversationsStore.showArchived) {
    await focusComposer()
    return
  }
  const generation = ++navigationGeneration
  navigationError.value = ''
  closeSourcePanel(false)
  conversationsStore.showArchived = false
  scopeStore.select(selection)
  chat.clearDisplayed()
  writeNavigationToUrl(null, selection)
  const scope = scopeStore.scope
  if (scope !== null) chat.newChat(scope)
  try {
    await conversationsStore.refresh(selection)
  } catch (error) {
    if (generation === navigationGeneration) navigationError.value = error instanceof Error ? error.message : String(error)
  }
  if (generation === navigationGeneration) await focusComposer()
}

async function openConversation(
  conversationId: string,
  options?: { markInterrupted?: boolean; fromHistory?: boolean },
): Promise<boolean> {
  const generation = ++navigationGeneration
  const previousSelection = selectedSourceScope.value
  const opened = await chat.openConversation(conversationId)
  if (!opened || generation !== navigationGeneration) return false
  if (options?.markInterrupted) chat.markInterrupted(conversationId)
  const restored = scopeStore.restoreFromConversationScope(chat.currentBuffer?.scope ?? null)
  if (restored !== null) saveLastScope(restored)
  if (!options?.fromHistory) writeNavigationToUrl(conversationId, restored)
  if (!navigationSelectionsEqual(previousSelection, restored)) {
    await conversationsStore.refresh(restored)
  }
  return generation === navigationGeneration
}

async function handleOpen(conversationId: string, fromHistory = false): Promise<void> {
  const generation = navigationGeneration + 1
  navigationError.value = ''
  closeSourcePanel(false)
  try {
    if (await openConversation(conversationId, { fromHistory })) {
      sidebarOpen.value = false
      if (!fromHistory) await focusComposer()
    }
  } catch (error) {
    if (generation === navigationGeneration) navigationError.value = error instanceof Error ? error.message : String(error)
  }
}

function handleNewChat(): void {
  navigationGeneration += 1
  closeSourcePanel(false)
  const scope = scopeStore.scope
  if (scope === null) return
  chat.newChat(scope)
  writeNavigationToUrl(null, selectedSourceScope.value)
  void focusComposer()
}

function resetAfterConversationRemoved(conversationId: string, options: { closeBuffer: boolean }): void {
  if (chat.currentKey !== conversationId) return
  navigationGeneration += 1
  closeSourcePanel(false)
  if (options.closeBuffer) chat.closeBuffer(conversationId)
  else chat.clearDisplayed()
  writeNavigationToUrl(null, selectedSourceScope.value)
  const scope = scopeStore.scope
  if (scope !== null) chat.newChat(scope)
}

function handleDeleted(conversationId: string): void {
  resetAfterConversationRemoved(conversationId, { closeBuffer: true })
}

function handleArchived(payload: { conversationId: string; title: string }): void {
  // 正在生成的会话归档后保留其后台缓冲区，避免重新打开时丢掉本轮流式状态或错位挂载。
  const isStreaming = chat.streamingConversationIds.has(payload.conversationId)
  resetAfterConversationRemoved(payload.conversationId, { closeBuffer: !isStreaming })
  showArchivedToast(payload)
}
</script>

<template>
  <AdminConsole v-if="isAdminMode" @exit="exitAdminConsole" />
  <div v-if="chatMounted" v-show="!isAdminMode" class="chat-shell" :class="{ 'sidebar-collapsed': effectiveSidebarCollapsed, 'sidebar-open': sidebarOpen, 'source-pane-open': activeSourcePanel !== null }">
    <button v-if="sidebarOpen" type="button" class="sidebar-backdrop" tabindex="-1" aria-label="关闭导航" @click="closeSidebar" />

    <aside
      id="chat-navigation"
      ref="navigation"
      class="chat-navigation"
      aria-label="聊天导航"
      :role="sidebarOpen && isMobile ? 'dialog' : undefined"
      :aria-modal="sidebarOpen && isMobile ? true : undefined"
    >
      <div class="sidebar-brand">
        <span class="brand-lockup">
          <img src="/favicon.svg" alt="" aria-hidden="true" class="brand-icon" />
          <span class="brand-wordmark">Trivae</span>
        </span>
        <button
          type="button"
          class="sidebar-admin-btn"
          data-testid="open-admin-btn"
          title="打开管理后台"
          @click="openAdminConsole()"
        >
          后台
        </button>
        <button ref="sidebarClose" type="button" class="icon-button" aria-label="收起侧栏" title="收起侧栏" @click="collapseSidebar">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
            <rect x="3" y="4" width="18" height="16" rx="3" />
            <path d="M9 4v16m6-11-3 3 3 3" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>
      </div>
      <ConversationSidebar
        @open="handleOpen"
        @new-chat="handleNewChat"
        @deleted="handleDeleted"
        @archived="handleArchived"
      />
      <SystemStatusBar ref="systemStatusBar" @status-change="systemStatus = $event" />
    </aside>

    <main
      class="chat-main"
      :class="{ 'is-empty-stage': isCenteredEmpty }"
      :inert="(sidebarOpen && isMobile) || (activeSourcePanel !== null && isNarrowSplit)"
    >
      <header class="chat-header">
        <button
          ref="sidebarToggle"
          type="button"
          class="icon-button sidebar-toggle"
          aria-label="展开侧栏"
          aria-controls="chat-navigation"
          :aria-expanded="isMobile ? sidebarOpen : !effectiveSidebarCollapsed"
          @click="expandSidebar"
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
            <rect x="3" y="4" width="18" height="16" rx="3" />
            <path d="M9 4v16" />
          </svg>
        </button>
        <span class="header-wordmark">
          <img src="/favicon.svg" alt="" aria-hidden="true" class="header-brand-icon" />
          <span>Trivae</span>
        </span>

        <div class="header-scope-wrap">
          <ScopeSwitcher
            :label="currentScopeDisplay.label"
            :title="currentScopeDisplay.title"
            @select="handleScopeSelect"
            @manage="openAdminConsole('groups')"
          />
          <button
            v-if="onebotOfflineAlert"
            type="button"
            class="header-offline-pill"
            data-testid="header-offline-pill"
            @click="openSystemStatusPanel"
          >
            <span class="system-dot offline" aria-hidden="true" />
            <span>{{ systemStatus?.onebot.qr_available ? '采集断开 · 扫码' : '采集已断开' }}</span>
          </button>
        </div>
      </header>

      <div ref="scrollContainer" class="chat-scroll">
        <div class="conversation-content" :class="{ 'is-empty': !currentBuffer?.items.length }">
          <div v-if="readinessText || navigationError || chat.sendingError" class="chat-error" role="alert">
            <span>{{ readinessText || navigationError || chat.sendingError }}</span>
            <button type="button" class="chat-error-dismiss" aria-label="关闭错误提示" @click="dismissError">×</button>
          </div>
          <div v-if="currentBuffer && currentBuffer.scope === null" class="read-only-hint" data-testid="read-only-hint">
            此对话未标记聊天范围；内容可回放，但不能继续发送。
          </div>

          <div v-if="!currentBuffer && scopeStore.catalogLoading" class="welcome"><p>正在读取群聊…</p></div>
          <div v-else-if="!currentBuffer && scopeStore.catalogError" class="welcome">
            <button type="button" class="welcome-start" @click="readinessText = ''; returnToChat()">重新加载群聊</button>
          </div>
          <div v-else-if="(!currentBuffer || isCenteredEmpty) && scopeStore.catalogLoaded && !scopeStore.sessions.length" class="welcome">
            <h1>从一个群聊开始</h1>
            <p>配置对话模型，导入记录，试着找回一句原话。</p>
            <button type="button" class="welcome-start" data-testid="start-setup" @click="openAdminConsole('setup')">开始设置与导入 →</button>
          </div>
          <div v-else-if="!currentBuffer" class="welcome welcome-fallback" data-testid="unselected-state">
            <h1>今天想了解什么？</h1>
            <button type="button" class="welcome-start" data-testid="welcome-start" @click="handleScopeSelect({ kind: 'all' })">
              进入全部群聊
            </button>
          </div>

          <div v-else-if="isCenteredEmpty" class="welcome" data-testid="draft-state">
            <h1>今天想了解什么？</h1>
          </div>

          <template v-for="(item, index) in currentBuffer?.items ?? []" :key="item.id">
            <div v-if="item.role === 'user'" class="user-turn">
              <div class="user-bubble">
                <blockquote v-if="splitQuotedUserMessage(item.content).quote" class="user-quote-preview">
                  {{ splitQuotedUserMessage(item.content).quote }}
                </blockquote>
                <div>{{ splitQuotedUserMessage(item.content).body }}</div>
              </div>
            </div>
            <AssistantTurn
              v-else
              :item="item"
              :conversation-id="currentBuffer?.conversationId ?? null"
              :question="precedingQuestion(currentBuffer?.items, index)"
              :active-source-turn-id="activeSourcePanel?.turnId ?? null"
              :can-follow-up="composerEnabled"
              @retry="handleRetry(item.id)"
              @inspect-source="openSourcePanel"
              @quote-followup="handleQuoteFollowUp"
            />
          </template>
        </div>

        <div v-if="!following && !isCenteredEmpty" class="follow-tail">
          <button type="button" class="follow-tail-button" aria-label="回到最新消息" @click="scrollToBottom">↓ 回到最新</button>
        </div>
      </div>

      <ChatComposer
        ref="composer"
        :context-key="currentBuffer"
        :centered="isCenteredEmpty"
        :disabled="!composerEnabled"
        :busy="chat.busy"
        :running="chat.activeStreamRequestId !== null"
        :calibrating="activeCalibrating"
        @send="handleSend"
        @stop="chat.stopCurrent()"
      >
        <button
          type="button" class="composer-model" data-testid="chat-model-settings" title="设置网页对话模型"
          @click="openAdminConsole('models')"
        >
          <svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
            <path d="M10 2 2 6l8 4 8-4-8-4ZM2 10l8 4 8-4M2 14l8 4 8-4" stroke-linejoin="round" />
          </svg>
          <span class="truncate">{{ systemStatus?.provider.status === 'ready' ? systemStatus.provider.model : '配置模型' }}</span>
          <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m6 4 4 4-4 4" /></svg>
        </button>
      </ChatComposer>

      <div v-if="isCenteredEmpty && scopeStore.sessions.length" class="empty-suggestions-wrap">
        <div class="suggestions">
          <button
            v-for="suggestion in suggestions"
            :key="suggestion.title"
            type="button"
            class="suggestion"
            @click="fillSuggestion(suggestion.query)"
          >
            <span>{{ suggestion.title }}</span>
          </button>
        </div>
      </div>
    </main>

    <div v-if="archivedToast" class="undo-toast" role="status" data-testid="archive-toast">
      <span class="undo-toast-text">已归档「{{ archivedToast.title }}」</span>
      <button type="button" class="undo-toast-btn" data-testid="undo-archive" @click="undoArchive">撤销</button>
    </div>

    <button
      v-if="activeSourcePanel && isNarrowSplit"
      type="button"
      class="source-pane-backdrop"
      tabindex="-1"
      aria-label="关闭来源面板"
      @click="closeSourcePanel(true)"
    />
    <SourceSidePanel
      v-if="activeSourcePanel"
      ref="sourceSidePanel"
      :target="activeSourcePanel"
      :is-narrow="isNarrowSplit"
      @close="closeSourcePanel(true)"
      @select="selectSourceIndex"
    />
  </div>
</template>
