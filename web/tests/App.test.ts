// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import App from '@/App.vue'
import { useChatStore, draftBufferKey } from '@/stores/chat'
import { useScopeStore } from '@/stores/scope'
import type { ConversationSummaryDTO } from '@/types/contracts'

const catalog = [
  { session_id: 's1', platform: 'wechat', name: '产品群', chat_type: 'group' },
  { session_id: 's2', platform: 'wechat', name: '研发群', chat_type: 'group' },
]

const chatModelsPayload = {
  status: 'ready',
  error: null,
  active_profile_id: 'deepseek-flash',
  active_provider: 'deepseek',
  active_model: 'deepseek-flash',
  active_reasoning_effort: 'low',
  profiles: [
    {
      id: 'deepseek-flash',
      provider: 'deepseek',
      model: 'deepseek-flash',
      ready: true,
      error_code: null,
      message: null,
      default_reasoning_effort: 'low',
      supported_reasoning_efforts: ['low', 'high', 'max'],
    },
    {
      id: 'gpt-6.3-astra',
      provider: 'chatgpt-plan',
      model: 'gpt-6.3-astra',
      ready: true,
      error_code: null,
      message: null,
      default_reasoning_effort: 'medium',
      supported_reasoning_efforts: ['medium', 'high'],
    },
  ],
}

function summary(
  conversationId: string,
  scope: ConversationSummaryDTO['scope'],
): ConversationSummaryDTO {
  return {
    conversation_id: conversationId,
    created_at: '2026-08-30T08:00:00+08:00',
    updated_at: '2026-08-30T08:00:00+08:00',
    title: conversationId,
    message_count: 0,
    preview: null,
    scope,
  }
}

const allSummary = summary('conv-all', { mode: 'all', max_results: 5_000 })
const scopedSummary = summary('conv-s1', { mode: 'sessions', session_ids: ['s1'], max_results: 5_000 })

function detail(summaryDto: ConversationSummaryDTO) {
  return JSON.stringify({ ...summaryDto, messages: [] })
}

describe('App source scope navigation', () => {
  beforeEach(() => {
    const memoryStorage = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => memoryStorage.get(key) ?? null,
      setItem: (key: string, value: string) => { memoryStorage.set(key, value) },
      removeItem: (key: string) => { memoryStorage.delete(key) },
      clear: () => { memoryStorage.clear() },
    })
    window.history.replaceState(null, '', '/')
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/models') return new Response(JSON.stringify(chatModelsPayload))
      if (url === '/api/source-sessions') return new Response(JSON.stringify(catalog))
      if (url === '/api/conversations?scope_mode=all&limit=100') {
        return new Response(JSON.stringify([allSummary]))
      }
      if (url === '/api/conversations?scope_mode=sessions&session_id=s1&limit=100') {
        return new Response(JSON.stringify([scopedSummary]))
      }
      if (url === '/api/conversations/conv-s1' && init?.method === 'PATCH') {
        return new Response(detail(scopedSummary))
      }
      if (url === '/api/conversations/conv-all' && init?.method === 'PATCH') {
        return new Response(detail(allSummary))
      }
      if (url === '/api/conversations/conv-s1') return new Response(detail(scopedSummary))
      if (url === '/api/conversations/conv-all') return new Response(detail(allSummary))
      return new Response('{}', { status: 404 })
    }))
  })

  afterEach(() => vi.unstubAllGlobals())

  it('requires a single explicit WeFlow group, even with a saved all scope', async () => {
    const pinia = createPinia()
    const wx = ['100', '200'].map(id => ({
      session_id: `wechat:${id}@chatroom`, platform: 'wechat', adapter: 'weflow_chatlab', name: '读书会', chat_type: 'group',
    }))
    const original = fetch
    const calls: string[] = []
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      calls.push(url)
      if (url === '/api/source-sessions') return Promise.resolve(new Response(JSON.stringify(wx)))
      if (url.startsWith('/api/conversations?')) return Promise.resolve(new Response('[]'))
      return original(input, init)
    }))
    window.history.replaceState(null, '', '/?scope=all')
    const wrapper = mount(App, { global: { plugins: [pinia] } })
    await flushPromises()
    const scopeStore = useScopeStore(pinia)
    expect(scopeStore.scope).toBeNull()
    expect(wrapper.get('textarea').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="weflow-disclosure"]').text()).toContain('当前模型')
    expect(wrapper.find('[data-testid="open-admin-btn"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="open-digest-btn"]').exists()).toBe(false)
    await wrapper.get('[data-testid="weflow-start"] button').trigger('click')
    expect(wrapper.find('[data-testid="scope-all"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="scope-manage"]').exists()).toBe(false)
    for (const id of ['100', '200']) {
      const option = wrapper.get(`[data-testid="scope-session-wechat:${id}@chatroom"]`)
      expect(option.text()).toContain(id)
      await option.trigger('click')
      await flushPromises()
      expect(scopeStore.scope).toEqual({ mode: 'sessions', session_ids: [`wechat:${id}@chatroom`] })
      expect(wrapper.get('[data-testid="current-scope"]').text()).toContain(`微信 · ${id} · 读书会`)
      expect(wrapper.get('textarea').attributes('disabled')).toBeUndefined()
      await wrapper.get('[data-testid="current-scope"]').trigger('click')
    }
    expect(calls.some(url => url.includes('scope_mode=all'))).toBe(false)
    scopeStore.select({ kind: 'session', sessionId: 'qq:100' })
    expect(scopeStore.scope).toBeNull()
    wrapper.unmount()
  })

  it('defaults to all-chats on initial open so the user can type immediately, and remembers last scope', async () => {
    const pinia = createPinia()
    const wrapper = mount(App, { global: { plugins: [pinia] } })
    await flushPromises()

    const scopeStore = useScopeStore(pinia)
    const chat = useChatStore(pinia)
    expect(scopeStore.selectedSourceScope).toEqual({ kind: 'all' })
    expect(chat.currentKey).toBe(draftBufferKey({ mode: 'all' }))
    expect(wrapper.find('[data-testid="draft-state"]').exists()).toBe(true)
    expect(wrapper.get('textarea').attributes('disabled')).toBeUndefined()

    await wrapper.get('[data-testid="current-scope"]').trigger('click')
    await wrapper.get('[data-testid="scope-session-s1"]').trigger('click')
    await flushPromises()
    expect(scopeStore.selectedSourceScope).toEqual({ kind: 'session', sessionId: 's1' })
    wrapper.unmount()

    window.history.replaceState(null, '', '/')
    const pinia2 = createPinia()
    const wrapper2 = mount(App, { global: { plugins: [pinia2] } })
    await flushPromises()
    expect(useScopeStore(pinia2).selectedSourceScope).toEqual({ kind: 'session', sessionId: 's1' })
    expect(wrapper2.get('[data-testid="current-scope"]').text()).toContain('产品群')
    wrapper2.unmount()
  })

  it('restores scope drafts on browser history navigation without pushing another entry', async () => {
    const pinia = createPinia()
    const wrapper = mount(App, { global: { plugins: [pinia] } })
    await flushPromises()
    await wrapper.get('.conversation-link').trigger('click')
    await flushPromises()
    expect(useChatStore(pinia).currentKey).toBe('conv-all')
    const length = window.history.length
    window.history.replaceState(null, '', '/?scope=all')
    window.dispatchEvent(new PopStateEvent('popstate'))
    await flushPromises()
    expect(useChatStore(pinia).currentKey).toBe(draftBufferKey({ mode: 'all' }))
    expect(window.history.length).toBe(length)
    wrapper.unmount()
  })

  it('keeps the admin page and original draft when a slow conversation resolves after leaving chat', async () => {
    const originalFetch = fetch
    let resolve!: (response: Response) => void
    const pending = new Promise<Response>(done => { resolve = done })
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/conversations/conv-all') return pending
      return originalFetch(input, init)
    }))
    const pinia = createPinia()
    const wrapper = mount(App, { global: { plugins: [pinia] } })
    await flushPromises()
    await wrapper.get('textarea').setValue('未发送')
    await wrapper.get('.conversation-link').trigger('click')
    await wrapper.get('[data-testid="chat-model-picker"]').trigger('click')
    await wrapper.get('[data-testid="chat-model-settings"]').trigger('click')
    resolve(new Response(detail(allSummary)))
    await flushPromises()
    expect(window.location.pathname).toBe('/admin')
    expect(window.location.search).toBe('?tab=models')
    expect(useChatStore(pinia).currentKey).toBe(draftBufferKey({ mode: 'all' }))
    await wrapper.get('[data-testid="admin-back-to-chat"]').trigger('click')
    await flushPromises()
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('未发送')
    wrapper.unmount()
  })

  it('switches model and reasoning effort inline in chat without jumping to admin', async () => {
    const originalFetch = fetch
    const streamPayloads: Array<Record<string, unknown>> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/conversations' && init?.method === 'POST') {
        return new Response(detail(allSummary), { status: 201 })
      }
      if (url === '/api/query/stream' && init?.method === 'POST') {
        streamPayloads.push(JSON.parse(String(init.body)) as Record<string, unknown>)
        return new Response('', { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      return originalFetch(input, init)
    }))
    const wrapper = mount(App, { global: { plugins: [createPinia()] } })
    await flushPromises()
    await wrapper.get('[data-testid="chat-model-picker"]').trigger('click')
    await flushPromises()
    expect(window.location.pathname).toBe('/')
    expect(wrapper.find('[data-testid="chat-model-popover"]').exists()).toBe(true)

    await wrapper.get('[data-testid="chat-model-option-gpt-6.3-astra"]').trigger('click')
    await wrapper.get('[data-testid="chat-effort-option-high"]').trigger('click')
    expect(wrapper.get('[data-testid="chat-model-picker"]').text()).toContain('gpt-6.3-astra')
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('high')

    await wrapper.get('textarea').setValue('今天群里聊了什么？')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(streamPayloads).toHaveLength(1)
    expect(streamPayloads[0]?.model_profile_id).toBe('gpt-6.3-astra')
    expect(streamPayloads[0]?.reasoning_effort).toBe('high')
    wrapper.unmount()
  })

  it('displays legacy env-configured model name truthfully when active_profile_id is null', async () => {
    const originalFetch = fetch
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/models') {
        return new Response(JSON.stringify({
          ...chatModelsPayload,
          active_profile_id: null,
          active_model: 'deepseek-v4-pro',
          active_reasoning_effort: null,
        }))
      }
      return originalFetch(input, init)
    }))
    const wrapper = mount(App, { global: { plugins: [createPinia()] } })
    await flushPromises()
    expect(wrapper.get('[data-testid="chat-model-picker"]').text()).toContain('deepseek-v4-pro')
    expect(wrapper.get('[data-testid="chat-model-picker"]').text()).not.toContain('deepseek-flash')
    wrapper.unmount()
  })

  it('keeps the first question when conversation creation fails', async () => {
    const originalFetch = fetch
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/conversations' && init?.method === 'POST') {
        return Promise.resolve(new Response(JSON.stringify({ detail: '创建失败，请稍后再试' }), { status: 500 }))
      }
      return originalFetch(input, init)
    }))
    const wrapper = mount(App, { global: { plugins: [createPinia()] } })
    await flushPromises()
    await wrapper.get('textarea').setValue('不能丢失的长问题')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('创建失败')
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('不能丢失的长问题')
    wrapper.unmount()
  })

  it('loads the matching scoped list when switching scopes via the header dropdown', async () => {
    const pinia = createPinia()
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { AssistantTurn: true, ConversationSidebar: true },
      },
    })
    await flushPromises()

    const chat = useChatStore(pinia)
    const scopeStore = useScopeStore(pinia)
    expect(scopeStore.selectedSourceScope).toEqual({ kind: 'all' })
    expect(wrapper.get('[data-testid="current-scope"]').text()).toContain('全部群聊')

    await wrapper.get('[data-testid="current-scope"]').trigger('click')
    await wrapper.get('[aria-label="搜索聊天范围"]').setValue('产品')
    expect(wrapper.find('[data-testid="scope-session-s2"]').exists()).toBe(false)
    await wrapper.get('[data-testid="scope-session-s1"]').trigger('click')
    await flushPromises()

    expect(scopeStore.selectedSourceScope).toEqual({ kind: 'session', sessionId: 's1' })
    expect(chat.currentKey).toBe(draftBufferKey({ mode: 'sessions', session_ids: ['s1'] }))
    expect(wrapper.get('[data-testid="current-scope"]').text()).toContain('产品群')
    wrapper.unmount()
  })

  it('surfaces catalog load failures explicitly without guessing a scope', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/source-sessions') {
        return new Response('{"detail":"boom"}', { status: 500 })
      }
      return new Response('{}', { status: 404 })
    }))
    const pinia = createPinia()
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { AssistantTurn: true, ConversationSidebar: true },
      },
    })
    await flushPromises()

    const scopeStore = useScopeStore(pinia)
    expect(scopeStore.catalogLoaded).toBe(false)
    expect(scopeStore.catalogError).toBe('boom')
    expect(scopeStore.selectedSourceScope).toBeNull()
    expect(scopeStore.scope).toBeNull()
    wrapper.unmount()
  })

  it('clears the main area when switching scopes and never opens the other scope history', async () => {
    const pinia = createPinia()
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { AssistantTurn: true, ConversationSidebar: true },
      },
    })
    await flushPromises()

    await wrapper.get('[data-testid="current-scope"]').trigger('click')
    await wrapper.get('[data-testid="scope-session-s1"]').trigger('click')
    await flushPromises()
    const chat = useChatStore(pinia)

    await chat.openConversation('conv-s1')
    await flushPromises()

    await wrapper.get('[data-testid="current-scope"]').trigger('click')
    await wrapper.get('[data-testid="scope-all"]').trigger('click')
    await flushPromises()

    expect(chat.currentKey).toBe(draftBufferKey({ mode: 'all' }))
    expect(chat.currentBuffer?.scope).toEqual({ mode: 'all' })
    expect(chat.buffers['conv-s1']).toBeDefined()
    wrapper.unmount()
  })

  it('restores the legal navigation scope and scoped list from the conversation URL', async () => {
    window.history.replaceState(null, '', '/?conversation_id=conv-s1')
    const pinia = createPinia()
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { AssistantTurn: true, ConversationSidebar: true },
      },
    })
    await flushPromises()

    const chat = useChatStore(pinia)
    const scopeStore = useScopeStore(pinia)
    expect(chat.currentKey).toBe('conv-s1')
    expect(scopeStore.selectedSourceScope).toEqual({ kind: 'session', sessionId: 's1' })
    const requestedUrls = (fetch as ReturnType<typeof vi.fn>).mock.calls.map((call) => String(call[0]))
    const listIndex = requestedUrls.indexOf('/api/conversations?scope_mode=sessions&session_id=s1&limit=100')
    const detailIndex = requestedUrls.indexOf('/api/conversations/conv-s1')
    expect(listIndex).toBeGreaterThan(detailIndex)
    expect(listIndex).toBeGreaterThan(-1)
    wrapper.unmount()
    window.history.replaceState(null, '', '/')
  })

  it('keeps legacy null-scope history read-only without mapping it to navigation', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/models') return new Response(JSON.stringify(chatModelsPayload))
      if (url === '/api/source-sessions') return new Response(JSON.stringify(catalog))
      if (url === '/api/conversations/conv-legacy') {
        return new Response(detail(summary('conv-legacy', null)))
      }
      return new Response('{}', { status: 404 })
    }))
    window.history.replaceState(null, '', '/?conversation_id=conv-legacy')
    const pinia = createPinia()
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { AssistantTurn: true, ConversationSidebar: true },
      },
    })
    await flushPromises()

    const chat = useChatStore(pinia)
    const scopeStore = useScopeStore(pinia)
    expect(chat.currentKey).toBe('conv-legacy')
    expect(scopeStore.selectedSourceScope).toBeNull()
    expect(wrapper.get('[data-testid="current-scope"]').text()).toContain('未标记范围')
    expect(wrapper.find('[data-testid="read-only-hint"]').exists()).toBe(true)
    wrapper.unmount()
    window.history.replaceState(null, '', '/')
  })

  it('fills redesigned preset suggestions without sending and omits redundant hint copy', async () => {
    const wrapper = mount(App, { attachTo: document.body, global: { plugins: [createPinia()], stubs: { AssistantTurn: true } } })
    await flushPromises()
    expect(wrapper.find('[data-testid="draft-state"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('本地工作空间')
    expect(wrapper.text()).not.toContain('划选回答内容可引用追问')
    expect(wrapper.text()).not.toContain('查找技术方案')
    const pills = wrapper.findAll('.suggestion')
    expect(pills).toHaveLength(3)
    await pills[0]!.trigger('click')
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toContain('24 小时')
    const urls = (fetch as ReturnType<typeof vi.fn>).mock.calls.map((call) => String(call[0]))
    expect(urls.some((url) => url.startsWith('/api/query'))).toBe(false)
    wrapper.unmount()
  })

  it('shows undo toast on archive and restores conversation when clicking undo', async () => {
    const patchCalls: Array<{ url: string; body: unknown }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/models') return new Response(JSON.stringify(chatModelsPayload))
      if (url === '/api/source-sessions') return new Response(JSON.stringify(catalog))
      if (url === '/api/conversations?scope_mode=all&limit=100') return new Response(JSON.stringify([allSummary]))
      if (url === '/api/conversations/conv-all' && init?.method === 'PATCH') {
        patchCalls.push({ url, body: JSON.parse(String(init.body)) })
        return new Response(detail(allSummary))
      }
      if (url === '/api/conversations/conv-all') return new Response(detail(allSummary))
      return new Response('{}', { status: 404 })
    }))

    const wrapper = mount(App, { global: { plugins: [createPinia()] } })
    await flushPromises()
    await wrapper.get('[data-testid="archive-conv-all"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="archive-toast"]').exists()).toBe(true)
    expect(wrapper.get('main.chat-main').find('[data-testid="archive-toast"]').exists()).toBe(false)
    await wrapper.get('[data-testid="undo-archive"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="archive-toast"]').exists()).toBe(false)
    expect(patchCalls).toEqual([
      { url: '/api/conversations/conv-all', body: { archived: true } },
      { url: '/api/conversations/conv-all', body: { archived: false } },
    ])
    wrapper.unmount()
  })

  it('preserves live streaming buffer when archiving mid-stream and does not stop stream on Esc closing scope popover', async () => {
    let releaseStream!: () => void
    const streamGate = new Promise<void>((resolve) => { releaseStream = resolve })
    const stopCalls: string[] = []
    const existingConv = {
      ...allSummary,
      messages: [
        { message_id: 'u0', ordinal: 0, role: 'user', content: '第一问', created_at: '2026-08-30T08:00:00Z', trace_id: null, process_projection: null },
        { message_id: 'a0', ordinal: 1, role: 'assistant', content: '第一答', created_at: '2026-08-30T08:00:05Z', trace_id: 'trace-0', process_projection: null, sources: [], limitations: [] },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/models') return new Response(JSON.stringify(chatModelsPayload))
      if (url === '/api/source-sessions') return new Response(JSON.stringify(catalog))
      if (url === '/api/conversations?scope_mode=all&limit=100') return new Response(JSON.stringify([allSummary]))
      if (url === '/api/conversations?scope_mode=all&limit=100&archived=true') return new Response(JSON.stringify([allSummary]))
      if (url === '/api/conversations/conv-all' && init?.method === 'PATCH') {
        return new Response(JSON.stringify({ ...existingConv, archived_at: '2026-08-30T09:00:00Z' }))
      }
      if (url === '/api/conversations/conv-all') return new Response(JSON.stringify(existingConv))
      if (url === '/api/query/stop') {
        stopCalls.push(url)
        return new Response(JSON.stringify({ status: 'abort_requested' }))
      }
      if (url === '/api/query/stream') {
        const encoder = new TextEncoder()
        const stream = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(encoder.encode(`${JSON.stringify({ type: 'stream.started', request_id: 'req-live', conversation_id: 'conv-all' })}\n`))
            await streamGate
            controller.enqueue(encoder.encode(`${JSON.stringify({ type: 'answer.delta', sequence: 1, content: '第二答' })}\n`))
            controller.enqueue(encoder.encode(`${JSON.stringify({
              type: 'stream.end',
              request_id: 'req-live',
              status: 'completed',
              conversation_id: 'conv-all',
              message_ordinal: 3,
              conversation_summary: { ...allSummary, archived_at: '2026-08-30T09:00:00Z' },
              sources: [],
              limitations: [],
            })}\n`))
            controller.close()
          },
        })
        return new Response(stream, { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      return new Response('{}', { status: 404 })
    }))

    window.history.replaceState(null, '', '/?conversation_id=conv-all')
    const pinia = createPinia()
    const wrapper = mount(App, { attachTo: document.body, global: { plugins: [pinia] } })
    await flushPromises()

    await wrapper.get('textarea').setValue('第二问')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()

    // 生成中打开范围下拉并按 Esc：仅关闭下拉，不得停止生成
    await wrapper.get('[data-testid="current-scope"]').trigger('click')
    expect(wrapper.find('.scope-popover').exists()).toBe(true)
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(wrapper.find('.scope-popover').exists()).toBe(false)
    expect(stopCalls).toHaveLength(0)

    // 生成中归档该对话，留普通列表等流结束：带 archived_at 的结束摘要不得把已归档会话插回普通列表
    await wrapper.get('[data-testid="archive-conv-all"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="conversation-conv-all"]').exists()).toBe(false)

    releaseStream()
    await flushPromises()
    expect(wrapper.find('[data-testid="conversation-conv-all"]').exists()).toBe(false)

    // 再从「已归档」重新打开，「第一答」不被污染且「第二答」挂在「第二问」下
    await wrapper.get('[data-testid="toggle-archived"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="conversation-conv-all"]').trigger('click')
    await flushPromises()
    const items = useChatStore(pinia).buffers['conv-all']?.items ?? []
    expect(items.map((item) => item.role)).toEqual(['user', 'assistant', 'user', 'assistant'])
    expect(items[1]!.role === 'assistant' ? items[1]!.answer : '').toBe('第一答')
    expect(items[2]!.role === 'user' ? items[2]!.content : '').toBe('第二问')
    expect(items[3]!.role === 'assistant' ? items[3]!.answer : '').toBe('第二答')

    wrapper.unmount()
    window.history.replaceState(null, '', '/')
  })

  it('opens split-pane source inspector alongside the answer and supports selection quote follow-up + retry', async () => {
    const streamPayloads: Record<string, unknown>[] = []
    let callCount = 0
    const convWithAnswer = {
      ...allSummary,
      messages: [
        { message_id: 'u1', ordinal: 0, role: 'user', content: 'agent 趋势是什么', created_at: '2026-08-30T08:00:00Z', trace_id: null, process_projection: null },
        {
          message_id: 'a1',
          ordinal: 1,
          role: 'assistant',
          content: '### 核心主线\n\n持久化运行时正在成为底座[[cite:1]]。',
          created_at: '2026-08-30T08:00:05Z',
          trace_id: 'trace-1',
          process_projection: null,
          answer_blocks: [{ block_id: 'b1', text: '### 核心主线\n\n持久化运行时正在成为底座[[cite:1]]。', source_indices: [1] }],
          sources: [
            {
              index: 1,
              kind: 'message',
              evidence_ids: ['e1'],
              relations: ['supports'],
              snapshot: {
                session_display: '研发群',
                author_display: 'JoyeBot',
                timestamp_ms: 1_725_000_000_000,
                timezone: 'UTC',
                excerpt: '简短摘录',
                excerpt_truncated: true,
                source_message_id: 'm1',
                urls: [],
              },
            },
          ],
        },
      ],
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/models') return new Response(JSON.stringify(chatModelsPayload))
      if (url === '/api/source-sessions') return new Response(JSON.stringify(catalog))
      if (url === '/api/conversations?scope_mode=all&limit=100') return new Response(JSON.stringify([allSummary]))
      if (url === '/api/conversations/conv-all') return new Response(JSON.stringify(convWithAnswer))
      if (url.includes('/sources/1/context')) {
        return new Response(JSON.stringify({
          outer_before: [{ internal_message_id: 'q0', session_id: 's1', session_display: '研发群', sender: '群友', timestamp: 900, content: '@JoyeBot 问个趋势', is_target: false }],
          messages: [{ internal_message_id: 'm1', session_id: 's1', session_display: '研发群', sender: 'JoyeBot', timestamp: 1000, content: '持久化完整原文', is_target: true }],
        }))
      }
      if (url === '/api/query/stream') {
        callCount += 1
        streamPayloads.push(JSON.parse(String(init?.body ?? '{}')))
        const status = callCount === 1 ? 'failed' : 'completed'
        return new Response(
          `${JSON.stringify({ type: 'stream.started', request_id: `r${callCount}`, conversation_id: 'conv-all' })}\n${JSON.stringify({ type: 'stream.end', request_id: `r${callCount}`, status, conversation_id: 'conv-all', sources: [], limitations: [] })}\n`,
          { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } },
        )
      }
      return new Response('{}', { status: 404 })
    }))

    window.history.replaceState(null, '', '/?conversation_id=conv-all')
    const wrapper = mount(App, { attachTo: document.body, global: { plugins: [createPinia()] } })
    await flushPromises()

    const citeBtn = wrapper.get('button.inline-cite-badge[data-cite-index="1"]')
    await citeBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('aside.source-pane').exists()).toBe(true)
    const closeSourceBtn = wrapper.get('[aria-label="关闭来源面板"]').element as HTMLButtonElement
    closeSourceBtn.focus()
    closeSourceBtn.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(wrapper.find('aside.source-pane').exists()).toBe(false)

    await citeBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('dialog').exists()).toBe(false)
    expect(wrapper.get('aside.source-pane').text()).toContain('@JoyeBot 问个趋势')
    expect(wrapper.get('aside.source-pane [data-source-content]').text()).toBe('持久化完整原文')

    await wrapper.get('[aria-label="关闭来源面板"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('aside.source-pane').exists()).toBe(false)
    expect(document.activeElement).toBe(citeBtn.element)

    const blockEl = wrapper.get('section.answer-block').element
    const badgeEl = wrapper.get('button.inline-cite-badge[data-cite-index="1"]').element
    const fakeRange = {
      commonAncestorContainer: wrapper.get('.answer-blocks').element,
      intersectsNode: (node: Node) => node === blockEl || node === badgeEl,
      getBoundingClientRect: () => ({ top: 100, left: 40, width: 120, height: 24 }),
    } as unknown as Range
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => fakeRange,
      toString: () => '持久化运行时正在成为底座',
      removeAllRanges: vi.fn(),
    } as unknown as Selection)

    await wrapper.get('.answer-blocks').trigger('mouseup')
    await wrapper.get('button.selection-quote-btn').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="composer-quote"]').text()).toContain('持久化运行时正在成为底座')

    await wrapper.findAll('.composer-quote-chip')[0]!.trigger('click')
    await flushPromises()
    expect(streamPayloads).toHaveLength(1)
    expect(streamPayloads[0]).toMatchObject({
      conversation_id: 'conv-all',
      quote: { source_message_ordinal: 1, source_indices: [1] },
    })

    const retryBtn = wrapper.findAll('button').find((b) => b.text() === '重试')
    expect(retryBtn).toBeDefined()
    await retryBtn!.trigger('click')
    await flushPromises()
    expect(streamPayloads).toHaveLength(2)
    expect(streamPayloads[1]?.quote).toEqual(streamPayloads[0]?.quote)

    wrapper.unmount()
    window.history.replaceState(null, '', '/')
  })
  it('keeps the conversation, scope and unsent text across a trip to admin', async () => {
    window.history.replaceState(null, '', '/?conversation_id=conv-s1')
    const pinia = createPinia()
    const wrapper = mount(App, { global: { plugins: [pinia] } })
    await flushPromises()
    await wrapper.get('textarea').setValue('还没写完的问题')
    await wrapper.get('[data-testid="open-admin-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="admin-back-to-chat"]').trigger('click')
    await flushPromises()
    expect(window.location.search).toBe('?conversation_id=conv-s1')
    expect(useChatStore(pinia).currentKey).toBe('conv-s1')
    expect(wrapper.get('textarea').element.value).toBe('还没写完的问题')
    wrapper.unmount()
  })

  it('shows all pulled reasoning levels and uses model default without fabricating effort on switch', async () => {
    const originalFetch = fetch
    const streamPayloads: Array<Record<string, unknown>> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/models') {
        return new Response(JSON.stringify({
          status: 'ready',
          error: null,
          active_profile_id: 'deepseek-flash',
          active_provider: 'deepseek',
          active_model: 'deepseek-flash',
          active_reasoning_effort: null,
          profiles: [
            {
              id: 'deepseek-flash',
              provider: 'deepseek',
              model: 'deepseek-flash',
              ready: true,
              error_code: null,
              message: null,
              default_reasoning_effort: 'high',
              supported_reasoning_efforts: ['low', 'high', 'max'],
            },
            {
              id: 'gpt-6.3-astra',
              provider: 'chatgpt-plan',
              model: 'gpt-6.3-astra',
              ready: true,
              error_code: null,
              message: null,
              default_reasoning_effort: 'low',
              supported_reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'],
            },
          ],
        }))
      }
      if (url === '/api/conversations' && init?.method === 'POST') {
        return new Response(detail(allSummary), { status: 201 })
      }
      if (url === '/api/query/stream' && init?.method === 'POST') {
        streamPayloads.push(JSON.parse(String(init.body)) as Record<string, unknown>)
        return new Response('', { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      return originalFetch(input, init)
    }))

    const wrapper = mount(App, { global: { plugins: [createPinia()] } })
    await flushPromises()
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('high')

    await wrapper.get('[data-testid="chat-model-picker"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="chat-model-option-gpt-6.3-astra"]').trigger('click')
    expect(wrapper.find('[data-testid="chat-effort-option-xhigh"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="chat-effort-option-ultra"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="chat-effort-option-persistent"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('low')

    await wrapper.get('textarea').setValue('用原生默认强度提问')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(streamPayloads[0]?.model_profile_id).toBe('gpt-6.3-astra')
    expect(streamPayloads[0]?.reasoning_effort).toBeUndefined()

    await wrapper.get('[data-testid="chat-model-picker"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="chat-effort-option-persistent"]').trigger('click')
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('persistent')
    await wrapper.get('textarea').setValue('用最高档位提问')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(streamPayloads[1]?.model_profile_id).toBe('gpt-6.3-astra')
    expect(streamPayloads[1]?.reasoning_effort).toBe('persistent')
    wrapper.unmount()
  })

  it('migrates legacy v1 localStorage effort and displays backend effective_reasoning_effort on model switch', async () => {
    window.localStorage.setItem(
      'trivae:chat-model-selection',
      JSON.stringify({ profileId: 'deepseek-flash', reasoningEffort: 'low' }),
    )
    const originalFetch = fetch
    const streamPayloads: Array<Record<string, unknown>> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/models') {
        return new Response(JSON.stringify({
          status: 'ready',
          error: null,
          active_profile_id: 'deepseek-flash',
          active_provider: 'deepseek',
          active_model: 'deepseek-flash',
          active_reasoning_effort: 'high',
          profiles: [
            {
              id: 'deepseek-flash',
              provider: 'deepseek',
              model: 'deepseek-flash',
              ready: true,
              error_code: null,
              message: null,
              default_reasoning_effort: 'high',
              effective_reasoning_effort: 'high',
              supported_reasoning_efforts: ['low', 'high', 'max'],
            },
            {
              id: 'deepseek-pro',
              provider: 'deepseek',
              model: 'deepseek-v4-pro',
              ready: true,
              error_code: null,
              message: null,
              default_reasoning_effort: 'low',
              effective_reasoning_effort: 'high',
              supported_reasoning_efforts: ['low', 'high'],
            },
          ],
        }))
      }
      if (url === '/api/conversations' && init?.method === 'POST') {
        return new Response(detail(allSummary), { status: 201 })
      }
      if (url === '/api/query/stream' && init?.method === 'POST') {
        streamPayloads.push(JSON.parse(String(init.body)) as Record<string, unknown>)
        return new Response('', { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } })
      }
      return originalFetch(input, init)
    }))

    const wrapper = mount(App, { global: { plugins: [createPinia()] } })
    await flushPromises()
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('high')
    const migrated = JSON.parse(window.localStorage.getItem('trivae:chat-model-selection') || '{}') as Record<string, unknown>
    expect(migrated).toEqual({ version: 2, profileId: 'deepseek-flash', reasoningEffort: null })

    await wrapper.get('[data-testid="chat-model-picker"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="chat-model-option-deepseek-pro"]').trigger('click')
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('high')
    await wrapper.get('textarea').setValue('验证渠道生效档位')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(streamPayloads[0]?.model_profile_id).toBe('deepseek-pro')
    expect(streamPayloads[0]?.reasoning_effort).toBeUndefined()

    await wrapper.get('[data-testid="chat-model-picker"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="chat-effort-option-low"]').trigger('click')
    expect(wrapper.get('[data-testid="chat-model-effort-badge"]').text()).toBe('low')
    await wrapper.get('textarea').setValue('覆盖回原生默认')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(streamPayloads[1]?.model_profile_id).toBe('deepseek-pro')
    expect(streamPayloads[1]?.reasoning_effort).toBe('low')
    wrapper.unmount()
  })

})
