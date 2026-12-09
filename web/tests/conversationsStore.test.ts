import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useConversationsStore } from '@/stores/conversations'
import type { ConversationSummaryDTO } from '@/types/contracts'

function summary(
  conversationId: string,
  updatedAt: string,
  scope: ConversationSummaryDTO['scope'],
): ConversationSummaryDTO {
  return {
    conversation_id: conversationId,
    created_at: updatedAt,
    updated_at: updatedAt,
    title: conversationId,
    message_count: 1,
    preview: conversationId,
    scope,
  }
}

const allSummary = summary('conv-all', '2026-08-30T10:00:00+08:00', { mode: 'all' })
const scopedSummary = summary('conv-s1', '2026-08-29T10:00:00+08:00', {
  mode: 'sessions',
  session_ids: ['s1'],
  max_results: 5_000,
})

function conversationsResponse(items: ConversationSummaryDTO[]): Response {
  return new Response(JSON.stringify(items))
}

describe('conversations store scoped fetch', () => {
  it('loads additional matching history without losing scope or search', async () => {
    setActivePinia(createPinia())
    const page = Array.from({ length: 100 }, (_, index) => ({ ...allSummary, conversation_id: `c${index}` }))
    const requests: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      requests.push(String(input))
      return new Response(JSON.stringify(requests.length === 1 ? page : [{ ...allSummary, conversation_id: 'old-match' }]))
    }))
    const store = useConversationsStore()
    await store.refresh({ kind: 'all' }, '尾部词')
    expect(store.hasMore).toBe(true)
    await store.loadMore()
    expect(store.conversations).toHaveLength(101)
    expect(requests[1]).toContain('scope_mode=all')
    expect(requests[1]).toContain('offset=100')
    expect(new URL(requests[1]!, 'http://test').searchParams.get('query')).toBe('尾部词')
    expect(store.hasMore).toBe(false)
    vi.unstubAllGlobals()
  })
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-08-30T12:00:00+08:00'))
  })

  afterEach(() => vi.useRealTimers())

  it('does not request anything while unselected and clears the list', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const store = useConversationsStore()
    store.conversations = [allSummary]

    await store.refresh(null)

    expect(fetchMock).not.toHaveBeenCalled()
    expect(store.conversations).toEqual([])
    expect(store.loaded).toBe(false)
    expect(store.loading).toBe(false)
    vi.unstubAllGlobals()
  })

  it('requests exact all and single-session selectors', async () => {
    const requests: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      requests.push(url)
      if (url === '/api/conversations?scope_mode=all&limit=100') {
        return new Response(JSON.stringify([allSummary]))
      }
      if (url === '/api/conversations?scope_mode=sessions&session_id=s1&limit=100') {
        return new Response(JSON.stringify([scopedSummary]))
      }
      return new Response('{}', { status: 404 })
    }))
    const store = useConversationsStore()
    await store.refresh({ kind: 'all' })
    expect(requests[0]).toBe('/api/conversations?scope_mode=all&limit=100')
    expect(store.conversations).toEqual([allSummary])
    expect(store.loaded).toBe(true)

    await store.refresh({ kind: 'session', sessionId: 's1' })
    expect(requests[1]).toBe('/api/conversations?scope_mode=sessions&session_id=s1&limit=100')
    expect(store.conversations).toEqual([scopedSummary])
    vi.unstubAllGlobals()
  })

  it('drops a late response from A after the user switched to B', async () => {
    type Resolve = (response: Response) => void
    const resolvers: Record<string, Resolve> = {}
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      return new Promise<Response>((resolve) => {
        resolvers[url] = resolve
      })
    }))
    const store = useConversationsStore()
    const refreshA = store.refresh({ kind: 'session', sessionId: 's1' })
    await Promise.resolve()
    const refreshB = store.refresh({ kind: 'session', sessionId: 's2' })
    await Promise.resolve()

    // B 的请求发出后，A 列表立即被清空；A 的延迟 response 到达也不能覆盖 B。
    expect(store.loading).toBe(true)
    resolvers['/api/conversations?scope_mode=sessions&session_id=s1&limit=100']?.(conversationsResponse([scopedSummary]))
    resolvers['/api/conversations?scope_mode=sessions&session_id=s2&limit=100']?.(
      conversationsResponse([summary('conv-s2', '2026-08-30T09:00:00+08:00', { mode: 'sessions', session_ids: ['s2'] })]),
    )
    await Promise.all([refreshA, refreshB])

    expect(store.conversations.map((item) => item.conversation_id)).toEqual(['conv-s2'])
    expect(store.loading).toBe(false)
    vi.unstubAllGlobals()
  })

  it('groups the scoped list by today/yesterday/earlier with stable ordering', () => {
    vi.stubGlobal('fetch', vi.fn())
    const store = useConversationsStore()
    store.conversations = [
      summary('earlier', '2026-08-28T10:00:00+08:00', { mode: 'all' }),
      summary('today-2', '2026-08-30T10:00:00+08:00', { mode: 'all' }),
      summary('yesterday', '2026-08-29T10:00:00+08:00', { mode: 'all' }),
      summary('today-1', '2026-08-30T09:00:00+08:00', { mode: 'all' }),
    ]

    expect(store.dateGroups.map((group) => [group.label, group.conversations.map((item) => item.conversation_id)]))
      .toEqual([
        ['今天', ['today-2', 'today-1']],
        ['昨天', ['yesterday']],
        ['更早', ['earlier']],
      ])
    vi.unstubAllGlobals()
  })

  it('updates title in place after rename without redundant list refresh and filters locally after delete', async () => {
    const requests: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push(`${init?.method ?? 'GET'} ${url}`)
      if (init?.method === 'PATCH') {
        return new Response(JSON.stringify({ ...allSummary, title: '改名' }))
      }
      if (init?.method === 'DELETE') {
        return new Response(JSON.stringify({ status: 'deleted' }))
      }
      return new Response(JSON.stringify([{ ...allSummary, title: '改名' }]))
    }))
    const store = useConversationsStore()
    await store.refresh({ kind: 'all' })

    await store.rename('conv-all', '改名')
    expect(requests).toContain('PATCH /api/conversations/conv-all')
    expect(requests.filter((entry) => entry.startsWith('GET '))).toHaveLength(1)
    expect(store.conversations[0]?.title).toBe('改名')

    await store.remove('conv-all')
    expect(requests).toContain('DELETE /api/conversations/conv-all')
    expect(store.conversations).toEqual([])
    vi.unstubAllGlobals()
  })

  it('refreshes server search results after rename when a search filter is active', async () => {
    const requests: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push(`${init?.method ?? 'GET'} ${url}`)
      if (init?.method === 'PATCH') {
        return new Response(JSON.stringify({ ...allSummary, title: '全新标题' }))
      }
      if (requests.length === 1) {
        return conversationsResponse([allSummary])
      }
      return conversationsResponse([])
    }))

    const store = useConversationsStore()
    await store.refresh({ kind: 'all' }, '旧词')
    expect(store.conversations).toHaveLength(1)
    await store.rename('conv-all', '全新标题')
    expect(store.conversations).toEqual([])
    expect(requests).toEqual([
      'GET /api/conversations?scope_mode=all&limit=100&query=%E6%97%A7%E8%AF%8D',
      'PATCH /api/conversations/conv-all',
      'GET /api/conversations?scope_mode=all&limit=100&query=%E6%97%A7%E8%AF%8D',
    ])
    vi.unstubAllGlobals()
  })

  it('prevents stale in-flight refresh or loadMore responses from overwriting upsertSummary or duplicating rows', async () => {
    const pendingResolvers: Array<(resp: Response) => void> = []
    vi.stubGlobal('fetch', vi.fn(async () => new Promise<Response>((resolve) => {
      pendingResolvers.push(resolve)
    })))

    const store = useConversationsStore()
    // 1. 清空搜索发出的 refresh 正在途时收到新摘要 -> 触发新刷新，旧快照不得覆盖新摘要。
    const firstRefresh = store.refresh({ kind: 'all' }, '')
    await Promise.resolve()
    const freshSummary = summary('conv-new', '2026-08-30T11:00:00+08:00', { mode: 'all' })
    store.upsertSummary(freshSummary)
    await Promise.resolve()
    expect(pendingResolvers).toHaveLength(2)
    pendingResolvers[0]?.(conversationsResponse([allSummary]))
    pendingResolvers[1]?.(conversationsResponse([freshSummary, allSummary]))
    await firstRefresh
    await Promise.resolve()
    expect(store.conversations.map((item) => item.conversation_id)).toEqual(['conv-new', 'conv-all'])

    // 2. loadMore 正在途时 upsertSummary 置顶了某条旧页会话 -> 取消旧分页请求且不产生重复行。
    store.hasMore = true
    const morePromise = store.loadMore()
    await Promise.resolve()
    const pinned = summary('conv-page2', '2026-08-30T12:00:00+08:00', { mode: 'all' })
    store.upsertSummary(pinned)
    pendingResolvers[2]?.(conversationsResponse([pinned]))
    await morePromise
    expect(store.conversations.filter((item) => item.conversation_id === 'conv-page2')).toHaveLength(1)
    vi.unstubAllGlobals()
  })
})
