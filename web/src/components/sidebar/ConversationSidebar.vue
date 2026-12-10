<script setup lang="ts">
/**
 * AI 对话侧栏：单行极简排版，支持全文搜索、重命名、一键静默归档与「已归档」视图切换。
 */
import { computed, nextTick, ref, watch } from 'vue'
import { useEventListener, watchDebounced } from '@vueuse/core'
import { storeToRefs } from 'pinia'
import { useChatStore } from '@/stores/chat'
import { useConversationsStore } from '@/stores/conversations'
import { useScopeStore } from '@/stores/scope'

const emit = defineEmits<{
  open: [conversationId: string]
  newChat: []
  deleted: [conversationId: string]
  archived: [payload: { conversationId: string; title: string }]
}>()

const chat = useChatStore()
const conversationsStore = useConversationsStore()
const scopeStore = useScopeStore()
const { currentKey } = storeToRefs(chat)
const { dateGroups, conversations, loaded, loading, query, error, hasMore, showArchived } = storeToRefs(conversationsStore)
const { scope, selectedSourceScope } = storeToRefs(scopeStore)

const hasSelection = computed(() => selectedSourceScope.value !== null)
const composerReady = computed(() => scope.value !== null)

const renaming = ref<string | null>(null)
const renameTitle = ref('')
const renameInput = ref<HTMLInputElement[] | null>(null)
const renameSaving = ref(false)
const openMenuId = ref<string | null>(null)
const search = ref('')
const actionError = ref('')

watch(query, (value) => { search.value = value })
watchDebounced(search, (value) => {
  if (value.trim() !== query.value) void conversationsStore.search(value)
}, { debounce: 250 })

useEventListener(document, 'click', (event) => {
  if (!openMenuId.value) return
  const target = event.target as HTMLElement | null
  if (!target?.closest('.conversation-menu-anchor')) openMenuId.value = null
})

useEventListener(
  window,
  'keydown',
  (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || !openMenuId.value) return
    event.preventDefault()
    event.stopImmediatePropagation()
    openMenuId.value = null
  },
  { capture: true },
)

function toggleMenu(conversationId: string): void {
  openMenuId.value = openMenuId.value === conversationId ? null : conversationId
}

async function confirmRename(conversationId: string): Promise<void> {
  if (renaming.value !== conversationId || renameSaving.value) return
  const title = renameTitle.value.trim()
  if (!title) {
    actionError.value = '对话名称不能为空'
    return
  }
  actionError.value = ''
  renameSaving.value = true
  try {
    await conversationsStore.rename(conversationId, title)
    renaming.value = null
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    renameSaving.value = false
  }
}

async function archive(conversationId: string, title: string): Promise<void> {
  openMenuId.value = null
  actionError.value = ''
  try {
    await conversationsStore.setArchived(conversationId, true)
    emit('archived', { conversationId, title })
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  }
}

async function unarchive(conversationId: string): Promise<void> {
  openMenuId.value = null
  actionError.value = ''
  try {
    await conversationsStore.setArchived(conversationId, false)
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  }
}

async function remove(conversationId: string): Promise<void> {
  openMenuId.value = null
  if (!window.confirm('彻底删除该对话？不会影响任何群聊记录。')) return
  actionError.value = ''
  try {
    await conversationsStore.remove(conversationId)
    if (currentKey.value === conversationId) emit('deleted', conversationId)
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  }
}

function startRename(conversationId: string, title: string): void {
  openMenuId.value = null
  actionError.value = ''
  renaming.value = conversationId
  renameTitle.value = title
  void nextTick(() => {
    renameInput.value?.[0]?.focus()
    renameInput.value?.[0]?.select()
  })
}
</script>

<template>
  <section class="history-section" data-testid="conversation-sidebar" aria-label="对话列表">
    <div v-if="!showArchived" class="sidebar-top-controls">
      <button
        type="button"
        class="new-chat-button"
        :disabled="!composerReady"
        data-testid="new-chat"
        @click="emit('newChat')"
      >
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
          <path d="M10 4.5v11M4.5 10h11" stroke-linecap="round" />
        </svg>
        <span>新建对话</span>
      </button>
    </div>

    <div v-else class="archived-header">
      <button
        type="button"
        class="archived-back-btn"
        data-testid="exit-archived"
        @click="conversationsStore.setShowArchived(false)"
      >
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <path d="M12.5 5 7.5 10l5 5" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
        <span>返回对话</span>
      </button>
      <span class="archived-badge">已归档</span>
    </div>

    <label v-if="hasSelection" class="sidebar-search">
      <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <circle cx="9" cy="9" r="5.5" />
        <path d="m13.5 13.5 3 3" stroke-linecap="round" />
      </svg>
      <input
        v-model="search"
        aria-label="搜索当前范围内的对话"
        :placeholder="showArchived ? '搜索已归档对话…' : '搜索对话…'"
        autocomplete="off"
      />
      <button
        v-if="search"
        type="button"
        class="sidebar-search-clear"
        aria-label="清空搜索"
        @click.prevent="search = ''"
      >
        ×
      </button>
    </label>

    <div v-if="actionError || error" class="sidebar-hint text-error" role="alert">
      {{ actionError || error }}
      <button v-if="error" type="button" class="retry-list" @click="conversationsStore.search(search)">重新加载</button>
    </div>

    <nav class="history-list" aria-label="历史对话">
      <template v-if="hasSelection">
        <div v-for="dateGroup in dateGroups" :key="dateGroup.label" class="date-group" data-testid="date-group">
          <div class="date-label">{{ dateGroup.label }}</div>
          <div
            v-for="conversation in dateGroup.conversations"
            :key="conversation.conversation_id"
            class="conversation-row"
            :class="{ selected: currentKey === conversation.conversation_id, 'menu-open': openMenuId === conversation.conversation_id }"
            :data-testid="`conversation-${conversation.conversation_id}`"
            @click="emit('open', conversation.conversation_id)"
          >
            <input
              v-if="renaming === conversation.conversation_id"
              ref="renameInput"
              v-model="renameTitle"
              class="rename-input"
              aria-label="对话名称"
              @keyup.enter="confirmRename(conversation.conversation_id)"
              @keyup.esc="renaming = null"
              @blur="confirmRename(conversation.conversation_id)"
              @click.stop
            />
            <template v-else>
              <button
                type="button"
                class="conversation-link"
                :aria-current="currentKey === conversation.conversation_id ? 'true' : undefined"
                :title="conversation.title"
                @click.stop="emit('open', conversation.conversation_id)"
              >
                <span v-if="chat.streamingConversationIds.has(conversation.conversation_id)" class="status-dot animate-pulse" aria-label="生成中" />
                <span class="conversation-title truncate">{{ conversation.title }}</span>
              </button>

              <div v-if="!showArchived" class="conversation-actions">
                <button
                  type="button"
                  class="row-icon-btn"
                  aria-label="归档"
                  title="归档"
                  :data-testid="`archive-${conversation.conversation_id}`"
                  @click.stop="archive(conversation.conversation_id, conversation.title)"
                >
                  <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
                    <rect x="3" y="4" width="14" height="3.5" rx="1" />
                    <path d="M4.5 7.5v7.5a1.5 1.5 0 0 0 1.5 1.5h8a1.5 1.5 0 0 0 1.5-1.5V7.5M8.2 11h3.6" stroke-linecap="round" />
                  </svg>
                </button>
                <div class="conversation-menu-anchor">
                  <button
                    type="button"
                    class="row-icon-btn"
                    aria-label="更多操作"
                    title="更多操作"
                    :aria-expanded="openMenuId === conversation.conversation_id"
                    @click.stop="toggleMenu(conversation.conversation_id)"
                  >
                    <svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
                      <circle cx="5" cy="10" r="1.4" />
                      <circle cx="10" cy="10" r="1.4" />
                      <circle cx="15" cy="10" r="1.4" />
                    </svg>
                  </button>
                  <div v-if="openMenuId === conversation.conversation_id" class="row-menu" role="menu" @click.stop>
                    <button type="button" role="menuitem" @click="startRename(conversation.conversation_id, conversation.title)">重命名</button>
                    <button type="button" role="menuitem" @click="archive(conversation.conversation_id, conversation.title)">归档</button>
                    <button type="button" role="menuitem" class="danger" @click="remove(conversation.conversation_id)">删除</button>
                  </div>
                </div>
              </div>

              <div v-else class="conversation-actions always-visible">
                <button
                  type="button"
                  class="row-text-btn"
                  aria-label="取消归档"
                  title="恢复到对话列表"
                  :data-testid="`unarchive-${conversation.conversation_id}`"
                  @click.stop="unarchive(conversation.conversation_id)"
                >
                  恢复
                </button>
                <button
                  type="button"
                  class="row-icon-btn danger"
                  aria-label="删除"
                  title="彻底删除"
                  @click.stop="remove(conversation.conversation_id)"
                >
                  <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
                    <path d="M4.5 6h11M8 6V4.5a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1V6m-6 0 .7 9.5a1.5 1.5 0 0 0 1.5 1.4h3.6a1.5 1.5 0 0 0 1.5-1.4L14 6" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                </button>
              </div>
            </template>
          </div>
        </div>

        <div v-if="loaded && conversations.length === 0 && !query" class="sidebar-hint" data-testid="empty-list">
          {{ showArchived ? '暂无已归档对话' : '还没有对话记录' }}
        </div>
        <div v-else-if="loading" class="sidebar-hint" data-testid="list-loading">加载中…</div>
        <div v-else-if="query && !dateGroups.length && !loading && !error" class="sidebar-hint">没有匹配的对话</div>
        <button v-if="hasMore" type="button" class="load-more" :disabled="loading" @click="conversationsStore.loadMore()">
          {{ loading ? '加载中…' : '加载更多' }}
        </button>
      </template>
      <div v-else class="sidebar-hint" data-testid="unselected-hint">请先在顶部选择聊天范围</div>
    </nav>

    <div v-if="hasSelection && !showArchived" class="sidebar-footer">
      <button
        type="button"
        class="archived-entry-btn"
        data-testid="toggle-archived"
        @click="conversationsStore.setShowArchived(true)"
      >
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
          <rect x="3" y="4" width="14" height="3.5" rx="1" />
          <path d="M4.5 7.5v7.5a1.5 1.5 0 0 0 1.5 1.5h8a1.5 1.5 0 0 0 1.5-1.5V7.5M8.2 11h3.6" stroke-linecap="round" />
        </svg>
        <span>已归档</span>
      </button>
    </div>
  </section>
</template>
