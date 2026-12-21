import type { SelectedSourceScope } from '@/utils/scope'
import type { AdminTabId } from '@/types/admin'

/**
 * 轻量导航URL：管理正式会话、范围草稿与 /admin 管理后台，不引入额外路由框架。
 *
 * 主动导航使用pushState支持前进后退；首次发送将同一个草稿条目replace为正式会话。
 */

const CONVERSATION_QUERY_PARAM = 'conversation_id'
const VALID_ADMIN_TABS = new Set<AdminTabId>(['overview', 'setup', 'models', 'groups', 'memory', 'traces', 'logs'])

export function isAdminUrl(): boolean {
  const pathname = window.location.pathname
  return pathname === '/admin' || pathname.startsWith('/admin/')
}

export function isDigestUrl(): boolean {
  const pathname = window.location.pathname
  return pathname === '/digests' || pathname.startsWith('/digests/')
}

export function readDigestIdFromUrl(): string | null {
  const value = new URLSearchParams(window.location.search).get('run_id')
  return value && value.trim() ? value.trim() : null
}

export function writeDigestUrl(runId: string | null = null, { replace = false } = {}): void {
  const url = new URL(window.location.href)
  url.pathname = '/digests'
  url.search = runId ? `?run_id=${encodeURIComponent(runId)}` : ''
  if (url.href === window.location.href) return
  if (replace) window.history.replaceState(null, '', url)
  else window.history.pushState(null, '', url)
}

export function readAdminTabFromUrl(): AdminTabId {
  const tab = new URLSearchParams(window.location.search).get('tab') as AdminTabId | null
  return tab && VALID_ADMIN_TABS.has(tab) ? tab : 'overview'
}

export function writeAdminUrl(tab: AdminTabId, { replace = false } = {}): void {
  const url = new URL(window.location.href)
  url.pathname = '/admin'
  url.search = tab === 'overview' ? '' : `?tab=${tab}`
  if (url.href === window.location.href) return
  if (replace) window.history.replaceState(null, '', url)
  else window.history.pushState(null, '', url)
}

export function readConversationIdFromUrl(): string | null {
  const value = new URLSearchParams(window.location.search).get(CONVERSATION_QUERY_PARAM)
  return value && value.trim() ? value : null
}

export function writeConversationIdToUrl(conversationId: string | null): void {
  const url = new URL(window.location.href)
  if (conversationId) {
    url.searchParams.set(CONVERSATION_QUERY_PARAM, conversationId)
    url.searchParams.delete('scope')
    url.searchParams.delete('session_id')
  } else {
    url.searchParams.delete(CONVERSATION_QUERY_PARAM)
  }
  window.history.replaceState(null, '', url)
}

/** 范围草稿也可刷新恢复；正式会话仍以其不可变scope为准。 */
export function readScopeFromUrl(): SelectedSourceScope {
  const params = new URLSearchParams(window.location.search)
  if (params.get('scope') === 'all') return { kind: 'all' }
  const sessionId = params.get('session_id')
  return sessionId ? { kind: 'session', sessionId } : null
}

/** 用户主动导航创建历史条目，数据加载和草稿转正使用replace。 */
export function writeNavigationToUrl(conversationId: string | null, selection: SelectedSourceScope): void {
  const url = new URL(window.location.href)
  if (isAdminUrl() || isDigestUrl()) {
    url.pathname = '/'
    url.search = ''
  }
  url.searchParams.delete('conversation_id')
  url.searchParams.delete('scope')
  url.searchParams.delete('session_id')
  if (conversationId) url.searchParams.set('conversation_id', conversationId)
  else if (selection?.kind === 'all') url.searchParams.set('scope', 'all')
  else if (selection?.kind === 'session') url.searchParams.set('session_id', selection.sessionId)
  if (url.href !== window.location.href) window.history.pushState(null, '', url)
}
