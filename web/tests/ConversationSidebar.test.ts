// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ConversationSidebar from '@/components/sidebar/ConversationSidebar.vue'
import { useChatStore } from '@/stores/chat'
import { useConversationsStore } from '@/stores/conversations'
import { useScopeStore } from '@/stores/scope'
import type { ConversationSummaryDTO } from '@/types/contracts'

const scopedSummary: ConversationSummaryDTO = {
  conversation_id: 'conv-s1',
  created_at: '2026-08-30T08:00:00+08:00',
  updated_at: '2026-08-30T08:00:00+08:00',
  title: '产品讨论',
  message_count: 0,
  preview: '讨论下一版功能',
  scope: { mode: 'sessions', session_ids: ['s1'], max_results: 5_000 },
}

const earlierSummary: ConversationSummaryDTO = {
  conversation_id: 'conv-old',
  created_at: '2026-08-20T08:00:00+08:00',
  updated_at: '2026-08-20T08:00:00+08:00',
  title: '更早的讨论',
  message_count: 2,
  preview: '历史内容',
  scope: { mode: 'sessions', session_ids: ['s1'], max_results: 5_000 },
}

describe('ConversationSidebar scope lifecycle', () => {
  let currentTitle = scopedSummary.title
  let archivedIds = new Set<string>()

  beforeEach(() => {
    currentTitle = scopedSummary.title
    archivedIds = new Set()
    vi.stubGlobal('confirm', vi.fn(() => true))
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/conversations/conv-s1' && init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as { title?: string; archived?: boolean }
        if (body.title) currentTitle = body.title
        if (body.archived === true) archivedIds.add('conv-s1')
        if (body.archived === false) archivedIds.delete('conv-s1')
        return new Response(
          JSON.stringify({
            ...scopedSummary,
            title: currentTitle,
            archived_at: archivedIds.has('conv-s1') ? '2026-08-30T10:00:00Z' : null,
            messages: [],
          }),
        )
      }
      if (url === '/api/conversations/conv-s1' && init?.method === 'DELETE') {
        return new Response(JSON.stringify({ status: 'deleted' }))
      }
      if (url === '/api/conversations/conv-s1') {
        return new Response(JSON.stringify({ ...scopedSummary, title: currentTitle, messages: [] }))
      }
      if (url === '/api/conversations?scope_mode=sessions&session_id=s1&limit=100') {
        const active = [{ ...scopedSummary, title: currentTitle }, earlierSummary].filter(
          (item) => !archivedIds.has(item.conversation_id),
        )
        return new Response(JSON.stringify(active))
      }
      if (url === '/api/conversations?scope_mode=sessions&session_id=s1&limit=100&archived=true') {
        const archived = [{ ...scopedSummary, title: currentTitle, archived_at: '2026-08-30T10:00:00Z' }].filter(
          (item) => archivedIds.has(item.conversation_id),
        )
        return new Response(JSON.stringify(archived))
      }
      return new Response('{}', { status: 404 })
    }))
  })

  afterEach(() => vi.unstubAllGlobals())

  it('emits open with immutable scope restore and supports date groups, menu rename, and delete', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-08-30T12:00:00+08:00'))
    const pinia = createPinia()
    const scopeStore = useScopeStore(pinia)
    scopeStore.sessions = [{ session_id: 's1', platform: 'wechat', name: '产品群', chat_type: 'group' }]
    scopeStore.select({ kind: 'session', sessionId: 's1' })
    const conversationsStore = useConversationsStore(pinia)
    conversationsStore.conversations = [{ ...scopedSummary }, { ...earlierSummary }]
    conversationsStore.loaded = true
    conversationsStore.activeSelection = { kind: 'session', sessionId: 's1' }
    const chat = useChatStore(pinia)
    chat.newChat({ mode: 'sessions', session_ids: ['s1'] })

    const wrapper = mount(ConversationSidebar, { global: { plugins: [pinia] } })

    const dateGroups = wrapper.findAll('[data-testid="date-group"]')
    expect(dateGroups.map((group) => group.find('.date-label').text())).toEqual(['今天', '更早'])

    await wrapper.get('[data-testid="conversation-conv-s1"]').trigger('click')
    expect(wrapper.emitted('open')).toEqual([['conv-s1']])

    await chat.openConversation('conv-s1')
    await flushPromises()
    expect(chat.currentKey).toBe('conv-s1')

    // 通过 ··· 菜单触发重命名
    const row = wrapper.get('[data-testid="conversation-conv-s1"]')
    await row.get('[aria-label="更多操作"]').trigger('click')
    await row.findAll('[role="menuitem"]').find((btn) => btn.text() === '重命名')!.trigger('click')
    const renameInput = wrapper.get('input[aria-label="对话名称"]')
    await renameInput.setValue('新版产品讨论')
    await renameInput.trigger('blur')
    await flushPromises()
    expect(currentTitle).toBe('新版产品讨论')

    // 通过 ··· 菜单触发删除
    await row.get('[aria-label="更多操作"]').trigger('click')
    await row.findAll('[role="menuitem"]').find((btn) => btn.text() === '删除')!.trigger('click')
    await flushPromises()
    expect(conversationsStore.conversations.map((item) => item.conversation_id)).toEqual(['conv-old'])
    expect(wrapper.emitted('deleted')).toEqual([['conv-s1']])

    await wrapper.get('[data-testid="new-chat"]').trigger('click')
    expect(wrapper.emitted('newChat')).toHaveLength(1)
    vi.useRealTimers()
    wrapper.unmount()
  })

  it('archives with one click without confirm and allows browsing and restoring archived chats', async () => {
    const confirmMock = vi.fn(() => true)
    vi.stubGlobal('confirm', confirmMock)
    const pinia = createPinia()
    const scopeStore = useScopeStore(pinia)
    scopeStore.sessions = [{ session_id: 's1', platform: 'wechat', name: '产品群', chat_type: 'group' }]
    scopeStore.select({ kind: 'session', sessionId: 's1' })
    const conversationsStore = useConversationsStore(pinia)
    conversationsStore.conversations = [{ ...scopedSummary }, { ...earlierSummary }]
    conversationsStore.loaded = true
    conversationsStore.activeSelection = { kind: 'session', sessionId: 's1' }

    const wrapper = mount(ConversationSidebar, { global: { plugins: [pinia] } })

    await wrapper.get('[data-testid="archive-conv-s1"]').trigger('click')
    await flushPromises()
    expect(confirmMock).not.toHaveBeenCalled()
    expect(conversationsStore.conversations.map((c) => c.conversation_id)).toEqual(['conv-old'])
    expect(wrapper.emitted('archived')).toEqual([[{ conversationId: 'conv-s1', title: '产品讨论' }]])

    // 切入已归档视图并恢复
    await wrapper.get('[data-testid="toggle-archived"]').trigger('click')
    await flushPromises()
    expect(conversationsStore.showArchived).toBe(true)
    expect(wrapper.find('[data-testid="conversation-conv-s1"]').exists()).toBe(true)

    await wrapper.get('[data-testid="unarchive-conv-s1"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="conversation-conv-s1"]').exists()).toBe(false)

    // 返回常规列表可见已恢复对话
    await wrapper.get('[data-testid="exit-archived"]').trigger('click')
    await flushPromises()
    expect(conversationsStore.showArchived).toBe(false)
    expect(wrapper.find('[data-testid="conversation-conv-s1"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('disables New Chat while no source scope is selected and shows the unselected hint', () => {
    const pinia = createPinia()
    const scopeStore = useScopeStore(pinia)
    scopeStore.sessions = [{ session_id: 's1', platform: 'wechat', name: '产品群', chat_type: 'group' }]
    const conversationsStore = useConversationsStore(pinia)
    conversationsStore.conversations = [scopedSummary]

    const wrapper = mount(ConversationSidebar, { global: { plugins: [pinia] } })
    expect(wrapper.get('[data-testid="new-chat"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="unselected-hint"]').text()).toContain('选择聊天范围')
    expect(wrapper.findAll('[data-testid="date-group"]')).toHaveLength(0)
    wrapper.unmount()
  })

  it('shows an empty state once the selected scope has no conversations', () => {
    const pinia = createPinia()
    const scopeStore = useScopeStore(pinia)
    scopeStore.select({ kind: 'all' })
    const conversationsStore = useConversationsStore(pinia)
    conversationsStore.conversations = []
    conversationsStore.loaded = true

    const wrapper = mount(ConversationSidebar, { global: { plugins: [pinia] } })
    expect(wrapper.get('[data-testid="new-chat"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="empty-list"]').text()).toContain('还没有对话记录')
    wrapper.unmount()
  })

  it('searches all saved content through the scoped API', async () => {
    const pinia = createPinia()
    useScopeStore(pinia).select({ kind: 'all' })
    const store = useConversationsStore(pinia)
    store.conversations = [scopedSummary, earlierSummary]
    store.loaded = true
    store.activeSelection = { kind: 'all' }
    vi.useFakeTimers()
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify([earlierSummary]))))
    const wrapper = mount(ConversationSidebar, { global: { plugins: [pinia] } })
    await wrapper.get('[aria-label="搜索当前范围内的对话"]').setValue('历史内容')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    expect(wrapper.find('[data-testid="conversation-conv-s1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="conversation-conv-old"]').exists()).toBe(true)
    expect(fetch).toHaveBeenCalledWith('/api/conversations?scope_mode=all&limit=100&query=%E5%8E%86%E5%8F%B2%E5%86%85%E5%AE%B9', expect.any(Object))
    vi.useRealTimers()
    wrapper.unmount()
  })
})
