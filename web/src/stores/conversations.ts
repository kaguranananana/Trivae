/**
 * Conversation 侧栏数据（list/rename/delete）。
 *
 * 列表请求是 selector-scoped：后端在 scope 过滤后再排序、limit；
 * 前端不再对全局最近列表做客户端过滤。generation guard 保证 A→B 切换时
 * 延迟到达的 A response 不能覆盖 B 的列表。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { api } from '@/api/client'
import type { ConversationSummaryDTO, ScopeRequest } from '@/types/contracts'
import { compileNavigationScope, normalizeSessionIds, type SelectedSourceScope, navigationSelectionsEqual } from '@/utils/scope'

export interface ConversationGroup {
  label: string
  conversations: ConversationSummaryDTO[]
}

const DATE_GROUP_ORDER = ['今天', '昨天', '更早'] as const

function groupLabel(updatedAtIso: string): string {
  const time = new Date(updatedAtIso).getTime()
  const now = new Date()
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  if (time >= startOfToday) return '今天'
  if (time >= startOfToday - 86_400_000) return '昨天'
  return '更早'
}

/** 把合法 ScopeRequest 编译为 bounded list selector；primary navigation 只产生 all 或单 session。 */
function toListSelector(scope: ScopeRequest): { scopeMode: 'all' | 'sessions'; sessionId?: string } {
  if (scope.mode === 'all') return { scopeMode: 'all' }
  const sessionIds = normalizeSessionIds(scope.session_ids)
  if (sessionIds.length !== 1) {
    throw new Error(`conversation list selector requires exactly one session, got ${sessionIds.length}`)
  }
  return { scopeMode: 'sessions', sessionId: sessionIds[0] }
}

export const useConversationsStore = defineStore('conversations', () => {
  const conversations = ref<ConversationSummaryDTO[]>([])
  const loaded = ref(false)
  const loading = ref(false)
  const query = ref('')
  const error = ref('')
  const hasMore = ref(false)
  const showArchived = ref(false)
  /** 最近一次 refresh 的 navigation selection；rename 后 scoped refresh 复用。 */
  const activeSelection = ref<SelectedSourceScope>(null)
  let generation = 0
  let activeFetchKind: 'none' | 'refresh' | 'loadMore' = 'none'

  const dateGroups = computed<ConversationGroup[]>(() => {
    const dateBuckets = new Map<string, ConversationSummaryDTO[]>()
    for (const conversation of conversations.value) {
      const label = groupLabel(conversation.updated_at)
      const bucket = dateBuckets.get(label) ?? []
      bucket.push(conversation)
      dateBuckets.set(label, bucket)
    }
    return DATE_GROUP_ORDER.flatMap((label) => {
      const conversationsForDate = dateBuckets.get(label)
      return conversationsForDate ? [{ label, conversations: conversationsForDate }] : []
    })
  })

  /**
   * 按当前 navigation selection 请求 scope 过滤后的列表。
   * selection=null 时不发请求：列表立即清空，显示未选择状态。
   */
  async function refresh(selection: SelectedSourceScope, search?: string): Promise<void> {
    const sameScope = navigationSelectionsEqual(selection, activeSelection.value)
    // 范围切换清空旧搜索，同范围刷新保留搜索条件。
    query.value = search ?? (sameScope ? query.value : '')
    error.value = ''
    hasMore.value = false
    generation += 1
    const requestGeneration = generation
    activeSelection.value = selection
    // 跨范围切换才清空旧列表；同范围刷新/搜索采用 stale-while-revalidate，彻底消除侧栏闪白。
    if (!sameScope || selection === null) {
      conversations.value = []
      loaded.value = false
    }
    const scopeRequest = compileNavigationScope(selection)
    if (scopeRequest === null) {
      loading.value = false
      activeFetchKind = 'none'
      return
    }
    loading.value = true
    activeFetchKind = 'refresh'
    try {
      const results = await api.conversations(
        toListSelector(scopeRequest),
        100,
        query.value,
        0,
        showArchived.value,
      )
      // race guard：只有仍是最新请求时才提交 response。
      if (requestGeneration !== generation) return
      conversations.value = results
      loaded.value = true
      hasMore.value = results.length === 100
    } catch (cause) {
      if (requestGeneration !== generation) return
      error.value = cause instanceof Error ? cause.message : String(cause)
      throw cause
    } finally {
      if (requestGeneration === generation) {
        loading.value = false
        activeFetchKind = 'none'
      }
    }
  }

  /** 收到 stream.end 摘要后原地置顶更新，0 额外请求、0 闪屏；若列表正在刷新则重拉新快照防回写覆盖。 */
  function upsertSummary(summary: ConversationSummaryDTO): void {
    if (query.value.trim() || Boolean(summary.archived_at) !== showArchived.value) return
    const scopeRequest = compileNavigationScope(activeSelection.value)
    if (!scopeRequest) return
    const matchesAll = scopeRequest.mode === 'all' && summary.scope?.mode === 'all'
    const matchesSession =
      scopeRequest.mode === 'sessions' &&
      summary.scope?.mode === 'sessions' &&
      summary.scope.session_ids?.length === 1 &&
      scopeRequest.session_ids?.[0] === summary.scope.session_ids[0]
    if (!matchesAll && !matchesSession) return
    if (activeFetchKind === 'refresh') {
      void refresh(activeSelection.value).catch(() => { /* 错误状态由 refresh 维护 */ })
      return
    }
    if (activeFetchKind === 'loadMore') {
      generation += 1
      loading.value = false
      activeFetchKind = 'none'
    }
    const remaining = conversations.value.filter((item) => item.conversation_id !== summary.conversation_id)
    conversations.value = [summary, ...remaining]
    loaded.value = true
  }

  /** 继续读取同一范围和搜索条件，失败保留已读结果及明确错误。 */
  async function loadMore(): Promise<void> {
    const scopeRequest = compileNavigationScope(activeSelection.value)
    if (!scopeRequest || loading.value || !hasMore.value) return
    const requestGeneration = generation
    loading.value = true
    activeFetchKind = 'loadMore'
    error.value = ''
    try {
      const results = await api.conversations(
        toListSelector(scopeRequest),
        100,
        query.value,
        conversations.value.length,
        showArchived.value,
      )
      if (requestGeneration !== generation) return
      const existingIds = new Set(conversations.value.map((item) => item.conversation_id))
      conversations.value.push(...results.filter((item) => !existingIds.has(item.conversation_id)))
      hasMore.value = results.length === 100
    } catch (cause) {
      if (requestGeneration === generation) error.value = cause instanceof Error ? cause.message : String(cause)
    } finally {
      if (requestGeneration === generation) {
        loading.value = false
        activeFetchKind = 'none'
      }
    }
  }

  /** 搜索覆盖当前范围所有已保存标题和消息正文，由服务器过滤后分页。 */
  async function search(text: string): Promise<void> {
    // refresh已保存具体错误，界面消费状态，不创建无人处理的Promise异常。
    try { await refresh(activeSelection.value, text.trim()) } catch { /* 错误由error原样展示。 */ }
  }

  async function rename(conversationId: string, title: string): Promise<void> {
    await api.renameConversation(conversationId, title)
    if (query.value.trim() || activeFetchKind === 'refresh') {
      await refresh(activeSelection.value)
      return
    }
    if (activeFetchKind === 'loadMore') {
      generation += 1
      loading.value = false
      activeFetchKind = 'none'
    }
    const trimmed = title.trim().slice(0, 120)
    const target = conversations.value.find((item) => item.conversation_id === conversationId)
    if (target && trimmed) target.title = trimmed
    else await refresh(activeSelection.value)
  }

  async function setShowArchived(archived: boolean): Promise<void> {
    if (showArchived.value === archived) return
    showArchived.value = archived
    conversations.value = []
    loaded.value = false
    try {
      await refresh(activeSelection.value, '')
    } catch {
      /* 错误由 error 原样展示。 */
    }
  }

  async function setArchived(conversationId: string, archived: boolean): Promise<void> {
    await api.archiveConversation(conversationId, archived)
    if (activeFetchKind === 'refresh') {
      await refresh(activeSelection.value)
      return
    }
    if (activeFetchKind === 'loadMore') {
      generation += 1
      loading.value = false
      activeFetchKind = 'none'
    }
    // 归档/恢复均会使该条目离开当前视图（常规列表 ↔ 已归档列表），立即移出，零闪烁。
    if (archived !== showArchived.value) {
      conversations.value = conversations.value.filter((item) => item.conversation_id !== conversationId)
    } else {
      await refresh(activeSelection.value)
    }
  }

  async function remove(conversationId: string): Promise<void> {
    // 只删除 AI conversation；canonical chat 数据不受影响。
    await api.deleteConversation(conversationId)
    if (activeFetchKind === 'refresh') {
      await refresh(activeSelection.value)
      return
    }
    if (activeFetchKind === 'loadMore') {
      generation += 1
      loading.value = false
      activeFetchKind = 'none'
    }
    conversations.value = conversations.value.filter((item) => item.conversation_id !== conversationId)
  }

  return {
    conversations,
    dateGroups,
    loaded,
    loading,
    activeSelection,
    query,
    error,
    hasMore,
    showArchived,
    refresh,
    upsertSummary,
    loadMore,
    search,
    setShowArchived,
    setArchived,
    rename,
    remove,
  }
})
