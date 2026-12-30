<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { onKeyStroke, useEventListener, useStorage } from '@vueuse/core'
import { api } from '@/api/client'
import { errorMessage } from '@/api/http'
import AdminConsole from '@/components/admin/AdminConsole.vue'
import ChatStage from '@/components/chat/ChatStage.vue'
import SourceSidePanel from '@/components/chat/SourceSidePanel.vue'
import ChatComposer from '@/components/composer/ChatComposer.vue'
import ModelPicker from '@/components/composer/ModelPicker.vue'
import DigestView from '@/components/digest/DigestView.vue'
import ChatSidebarShell from '@/components/sidebar/ChatSidebarShell.vue'
import { useAppShell } from '@/composables/useAppShell'
import { useChatStore } from '@/stores/chat'
import { useConversationsStore } from '@/stores/conversations'
import { useScopeStore } from '@/stores/scope'
import type { AdminTabId } from '@/types/admin'
import type {
  ChatModelSelection,
  FollowUpQuote,
  FollowUpQuoteRequestDTO,
  SystemStatusDTO,
} from '@/types/contracts'
import { describeScope, navigationSelectionsEqual, type SelectedSourceScope } from '@/utils/scope'
import {
  isAdminUrl,
  isDigestUrl,
  readConversationIdFromUrl,
  readScopeFromUrl,
  writeAdminUrl,
  writeConversationIdToUrl,
  writeDigestUrl,
  writeNavigationToUrl,
} from '@/utils/url'

const chat = useChatStore()
const conversationsStore = useConversationsStore()
const scopeStore = useScopeStore()
const { currentBuffer } = storeToRefs(chat)
const { selectedSourceScope } = storeToRefs(scopeStore)

const readinessText = ref('')
const navigationError = ref('')
let navigationGeneration = 0

const sourceSidePanel = ref<InstanceType<typeof SourceSidePanel> | null>(null)
const chatStage = ref<InstanceType<typeof ChatStage> | null>(null)
const sidebarShell = ref<InstanceType<typeof ChatSidebarShell> | null>(null)
const composer = ref<InstanceType<typeof ChatComposer> | null>(null)
const modelPicker = ref<InstanceType<typeof ModelPicker> | null>(null)
const selectedChatModel = ref<ChatModelSelection | null>(null)
const systemStatus = ref<SystemStatusDTO | null>(null)
const isAdminMode = ref(isAdminUrl())
const isDigestMode = ref(isDigestUrl())
const chatMounted = ref(!isAdminMode.value && !isDigestMode.value)
const webSearchAvailable = ref(false)
const webSearchEnabled = useStorage('trivae:web-search', true)

const {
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
} = useAppShell({
  getNavigationEl: () => sidebarShell.value?.getNavigationEl() ?? null,
  focusSidebarClose: () => sidebarShell.value?.focusClose(),
  focusSidebarToggle: () => chatStage.value?.focusSidebarToggle(),
  focusSourceClose: () => sourceSidePanel.value?.focusClose(),
  unarchiveConversation: (id) => conversationsStore.setArchived(id, false),
  navigationError,
})

function enterSubView(mode: 'admin' | 'digest'): void {
  navigationGeneration += 1
  chat.cancelPendingOpen()
  sidebarOpen.value = false
  closeSourcePanel(false)
  isAdminMode.value = mode === 'admin'
  isDigestMode.value = mode === 'digest'
}

function openAdminConsole(tab: AdminTabId = 'overview'): void {
  writeAdminUrl(tab)
  enterSubView('admin')
}

function openDigestView(): void {
  writeDigestUrl()
  enterSubView('digest')
}

async function exitDigestView(): Promise<void> {
  writeNavigationToUrl(currentBuffer.value?.conversationId ?? null, selectedSourceScope.value)
  await returnToChat()
}

async function handleDigestAsk(payload: { sessionId: string | null; prompt: string }): Promise<void> {
  const selection: SelectedSourceScope = payload.sessionId
    ? { kind: 'session', sessionId: payload.sessionId }
    : { kind: 'all' }
  if (!scopeStore.weflowMode) saveLastScope(selection)
  writeNavigationToUrl(null, selection)
  await returnToChat()
  if (!scopeStore.catalogLoaded) await scopeStore.load()
  scopeStore.select(selection)
  if (scopeStore.scope) chat.newChat(scopeStore.scope)
  await nextTick()
  composer.value?.setDraft(payload.prompt)
}

async function exitAdminConsole(sessionId?: string): Promise<void> {
  if (sessionId) {
    const selection = { kind: 'session', sessionId } as const
    if (!scopeStore.weflowMode) saveLastScope(selection)
    writeNavigationToUrl(null, selection)
    await returnToChat()
    return
  }
  writeNavigationToUrl(currentBuffer.value?.conversationId ?? null, selectedSourceScope.value)
  await returnToChat()
}

async function returnToChat(): Promise<void> {
  const wasMounted = chatMounted.value
  chatMounted.value = true
  isAdminMode.value = false
  isDigestMode.value = false
  if (wasMounted) {
    void sidebarShell.value?.refreshStatus({ silent: true })
    void modelPicker.value?.refresh()
  }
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

const currentScopeDisplay = computed(() => {
  if (currentBuffer.value) return describeScope(currentBuffer.value.scope, scopeStore.sessions)
  if (selectedSourceScope.value === null) return { label: '未选择范围', title: '未选择范围' }
  return describeScope(scopeStore.scope, scopeStore.sessions)
})

const composerEnabled = computed(() => currentBuffer.value?.scope != null)
const isCenteredEmpty = computed(
  () => currentBuffer.value !== null && currentBuffer.value.items.length === 0 && currentBuffer.value.scope !== null,
)
const errorBanner = computed(() => readinessText.value || navigationError.value || chat.sendingError || '')

function handleQuoteFollowUp(quote: FollowUpQuote): void {
  if (!composerEnabled.value) return
  composer.value?.setQuote(quote)
}

async function focusComposer(): Promise<void> {
  sidebarOpen.value = false
  await nextTick()
  if (!isMobile.value) composer.value?.focus()
}

function resolveDefaultSelection(): SelectedSourceScope {
  if (!scopeStore.catalogLoaded || scopeStore.weflowMode) return null
  const saved = savedScope.value
  if (saved?.kind === 'session' && scopeStore.sessions.some((s) => s.session_id === saved.sessionId)) {
    return saved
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
    if (selection === null && allowDefault) selection = resolveDefaultSelection()
    scopeStore.select(selection)
    const scope = scopeStore.scope
    if (scope) chat.newChat(scope)
    await conversationsStore.refresh(scopeStore.selectedSourceScope)
  } catch (error) {
    if (generation === navigationGeneration) navigationError.value = errorMessage(error)
  }
}

onMounted(async () => {
  void api.readiness()
    .then((res) => {
      webSearchAvailable.value = Boolean(res.web_search?.available)
    })
    .catch((err) => {
      if (!(err instanceof Error && err.message.startsWith('404'))) {
        console.warn('readiness check failed', err)
      }
    })
  isAdminMode.value = isAdminUrl()
  isDigestMode.value = !isAdminMode.value && isDigestUrl()
  if (isAdminMode.value || isDigestMode.value) return
  await scopeStore.load()
  if (scopeStore.catalogError) readinessText.value = `聊天范围加载失败：${scopeStore.catalogError}`
  await restoreUrl(true)
})

useEventListener(window, 'popstate', () => {
  const adminNow = isAdminUrl()
  const digestNow = !adminNow && isDigestUrl()
  if (adminNow) enterSubView('admin')
  else if (digestNow) enterSubView('digest')
  else if (isAdminMode.value || isDigestMode.value) void returnToChat()
  else {
    void (async () => {
      if (!scopeStore.catalogLoaded) await scopeStore.load()
      await restoreUrl(true)
    })()
  }
})

onKeyStroke('Escape', (event) => {
  if (isAdminMode.value || isDigestMode.value || event.defaultPrevented || (event.target as HTMLElement)?.closest('dialog')) return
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
        navigationError.value = errorMessage(error)
      })
    },
    (conversationId) => {
      if (!isAdminMode.value && !isDigestMode.value && chat.currentBuffer?.conversationId === conversationId) {
        writeConversationIdToUrl(conversationId)
      }
    },
    accepted,
    quote,
    selectedChatModel.value,
    webSearchAvailable.value && webSearchEnabled.value,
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
  if (!scopeStore.weflowMode) saveLastScope(selection)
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
    await conversationsStore.refresh(scopeStore.selectedSourceScope)
  } catch (error) {
    if (generation === navigationGeneration) navigationError.value = errorMessage(error)
  }
  if (generation === navigationGeneration) await focusComposer()
}

async function openConversation(conversationId: string, fromHistory = false): Promise<boolean> {
  const generation = ++navigationGeneration
  const previousSelection = selectedSourceScope.value
  const opened = await chat.openConversation(conversationId)
  if (!opened || generation !== navigationGeneration) return false
  const restored = scopeStore.restoreFromConversationScope(chat.currentBuffer?.scope ?? null)
  if (restored !== null && !scopeStore.weflowMode) saveLastScope(restored)
  if (!fromHistory) writeNavigationToUrl(conversationId, restored)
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
    if (await openConversation(conversationId, fromHistory)) {
      sidebarOpen.value = false
      if (!fromHistory) await focusComposer()
    }
  } catch (error) {
    if (generation === navigationGeneration) navigationError.value = errorMessage(error)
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
  <AdminConsole v-if="isAdminMode" @exit="exitAdminConsole" @open-digest="openDigestView" />
  <DigestView v-else-if="isDigestMode" @exit="exitDigestView" @ask="handleDigestAsk" @open-admin="openAdminConsole($event)" />
  <div
    v-if="chatMounted"
    v-show="!isAdminMode && !isDigestMode"
    class="chat-shell"
    :class="{ 'sidebar-collapsed': effectiveSidebarCollapsed, 'sidebar-open': sidebarOpen, 'source-pane-open': activeSourcePanel !== null }"
  >
    <ChatSidebarShell
      ref="sidebarShell"
      :sidebar-open="sidebarOpen"
      :is-mobile="isMobile"
      @close-sidebar="closeSidebar"
      @collapse-sidebar="collapseSidebar"
      @open-digest="openDigestView"
      @open-admin="openAdminConsole()"
      @open-conversation="handleOpen"
      @new-chat="handleNewChat"
      @deleted="handleDeleted"
      @archived="handleArchived"
      @status-change="systemStatus = $event"
    />

    <ChatStage
      ref="chatStage"
      :current-buffer="currentBuffer"
      :is-centered-empty="isCenteredEmpty"
      :inert="(sidebarOpen && isMobile) || (activeSourcePanel !== null && isNarrowSplit)"
      :is-mobile="isMobile"
      :sidebar-open="sidebarOpen"
      :effective-sidebar-collapsed="effectiveSidebarCollapsed"
      :scope-display="currentScopeDisplay"
      :onebot-offline-alert="onebotOfflineAlert"
      :onebot-qr-available="Boolean(systemStatus?.onebot.qr_available)"
      :error-banner="errorBanner"
      :catalog-loading="scopeStore.catalogLoading"
      :catalog-error="scopeStore.catalogError"
      :catalog-loaded="scopeStore.catalogLoaded"
      :has-sessions="scopeStore.sessions.length > 0"
      :active-source-turn-id="activeSourcePanel?.turnId ?? null"
      :composer-enabled="composerEnabled"
      @expand-sidebar="expandSidebar"
      @select-scope="handleScopeSelect"
      @open-admin-groups="openAdminConsole('groups')"
      @open-admin-setup="openAdminConsole('setup')"
      @open-system-status="sidebarShell?.openStatusPanel()"
      @dismiss-error="dismissError"
      @reload-catalog="readinessText = ''; returnToChat()"
      @retry-turn="handleRetry"
      @inspect-source="openSourcePanel"
      @quote-followup="handleQuoteFollowUp"
      @fill-suggestion="composer?.setDraft($event)"
    >
      <template #composer>
        <ChatComposer
          ref="composer"
          :context-key="currentBuffer"
          :centered="isCenteredEmpty"
          :disabled="!composerEnabled"
          :busy="chat.busy"
          :running="chat.activeStreamRequestId !== null"
          @send="handleSend"
          @stop="chat.stopCurrent()"
        >
          <ModelPicker
            ref="modelPicker"
            :weflow-mode="scopeStore.weflowMode"
            :fallback-model="systemStatus?.provider.model"
            :fallback-status="systemStatus?.provider.status"
            :disabled="chat.busy || chat.activeStreamRequestId !== null"
            @update:selection="selectedChatModel = $event"
            @open-admin="openAdminConsole('models')"
          />
          <button
            v-if="webSearchAvailable"
            type="button"
            class="web-search-toggle"
            :class="{ active: webSearchEnabled }"
            :aria-pressed="webSearchEnabled"
            :disabled="chat.busy || chat.activeStreamRequestId !== null"
            data-testid="web-search-toggle"
            title="开启后同时结合群聊记录与 TinyFish 联网搜索回答问题"
            @click="webSearchEnabled = !webSearchEnabled"
          >
            <span class="web-search-dot" aria-hidden="true" />
            <span>联网</span>
          </button>
        </ChatComposer>
      </template>
    </ChatStage>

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
