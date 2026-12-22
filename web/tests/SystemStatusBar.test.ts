// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import SystemStatusBar from '@/components/sidebar/SystemStatusBar.vue'
import type { SystemStatusDTO } from '@/types/contracts'

const NOW_MS = Date.UTC(2026, 11, 11, 1, 30, 0)

function makeStatus(overrides?: Partial<SystemStatusDTO>): SystemStatusDTO {
  return {
    checked_at_ms: NOW_MS,
    today_start_ms: NOW_MS - 3_600_000,
    database: {
      status: 'ready',
      session_count: 13,
      message_count: 1170599,
      today_message_count: 42,
      latest_message_timestamp_ms: NOW_MS - 120_000,
    },
    semantic: {
      status: 'stale',
      canonical_message_count: 1170599,
      indexed_message_count: 1169599,
      lag_messages: 1000,
      last_error: null,
    },
    provider: { status: 'ready', provider: 'deepseek', model: 'deepseek-flash' },
    onebot: {
      configured: true,
      status: 'online',
      ws_connections: 1,
      qr_available: false,
      inserted: 649,
      errors: 0,
      backfill_inserted: 12,
      last_backfill_at: NOW_MS - 180_000,
    },
    ...overrides,
  }
}

describe('SystemStatusBar', () => {
  beforeEach(() => {
    vi.stubGlobal('URL', {
      createObjectURL: vi.fn(() => 'blob:mock-qr'),
      revokeObjectURL: vi.fn(),
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
  })

  it('renders online status with today message count and detail popover', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/system/status') {
        return new Response(JSON.stringify(makeStatus()), { status: 200 })
      }
      return new Response('{}', { status: 404 })
    }))

    const wrapper = mount(SystemStatusBar, { attachTo: document.body })
    await flushPromises()

    const trigger = wrapper.get('[data-testid="system-status-trigger"]')
    expect(trigger.text()).toContain('实时在线 · 今日 +42')
    expect(trigger.classes()).not.toContain('is-offline')

    await trigger.trigger('click')
    await flushPromises()
    const popover = document.body.querySelector('[data-testid="system-status-popover"]')
    expect(popover).not.toBeNull()
    expect(popover?.textContent).toContain('NapCat 在线（WS 1）')
    expect(popover?.textContent).toContain('+42 条')
    expect(popover?.textContent).toContain('向量滞后 1,000 条')
    expect(popover?.textContent).toContain('累计补入 12 条')
    expect(document.body.querySelector('[data-testid="onebot-qr-section"]')).toBeNull()
    wrapper.unmount()
  })

  it('shows offline alert, loads QR image, and clears QR once reconnected', async () => {
    let online = false
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/system/status') {
        return new Response(
          JSON.stringify(
            makeStatus({
              onebot: online
                ? { configured: true, status: 'online', ws_connections: 1, qr_available: false }
                : { configured: true, status: 'offline', ws_connections: 0, qr_available: true },
            }),
          ),
          { status: 200 },
        )
      }
      if (url.startsWith('/api/system/onebot-qrcode')) {
        return new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
          status: 200,
          headers: { 'Content-Type': 'image/png', 'X-QR-Updated-At': String(NOW_MS - 10_000) },
        })
      }
      return new Response('{}', { status: 404 })
    })
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(SystemStatusBar, { attachTo: document.body })
    await flushPromises()

    const trigger = wrapper.get('[data-testid="system-status-trigger"]')
    expect(trigger.classes()).toContain('is-offline')
    expect(trigger.text()).toContain('采集已断开 · 点击扫码')

    await trigger.trigger('click')
    await flushPromises()

    const qrImg = document.body.querySelector<HTMLImageElement>('[data-testid="onebot-qr-image"]')
    expect(qrImg).not.toBeNull()
    expect(qrImg?.src).toBe('blob:mock-qr')

    online = true
    const refreshBtn = document.body.querySelector<HTMLButtonElement>('[data-testid="system-status-refresh"]')
    refreshBtn?.click()
    await flushPromises()

    expect(document.body.querySelector('[data-testid="onebot-qr-section"]')).toBeNull()
    expect(document.body.textContent).toContain('NapCat 已重新上线')
    wrapper.unmount()
  })

  it('stays calm in local unconfigured mode without requesting QR', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/system/status') {
        return new Response(
          JSON.stringify(
            makeStatus({
              onebot: { configured: false, status: 'unconfigured', ws_connections: 0, qr_available: false },
            }),
          ),
          { status: 200 },
        )
      }
      return new Response('{}', { status: 404 })
    })
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(SystemStatusBar, { attachTo: document.body })
    await flushPromises()

    const trigger = wrapper.get('[data-testid="system-status-trigger"]')
    expect(trigger.classes()).not.toContain('is-offline')
    expect(trigger.text()).toContain('今日 +42')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('shows completed semantic status as synced and surfaces last_error when stale', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/system/status') {
        return new Response(
          JSON.stringify(
            makeStatus({
              semantic: {
                status: 'completed',
                canonical_message_count: 1170599,
                indexed_message_count: 1170599,
                lag_messages: 0,
                last_error: null,
                updated_at: NOW_MS - 60_000,
              },
            }),
          ),
          { status: 200 },
        )
      }
      return new Response('{}', { status: 404 })
    }))

    const wrapper = mount(SystemStatusBar, { attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-testid="system-status-trigger"]').trigger('click')
    await flushPromises()
    const popover = document.body.querySelector('[data-testid="system-status-popover"]')
    expect(popover?.textContent).toContain('词法实时 · 向量已同步')
    wrapper.unmount()
  })

  it('marks stale QR code as expired and triggers POST refresh to regenerate', async () => {
    const staleTs = Date.now() - 180_000
    const freshTs = Date.now()
    let refreshCalls = 0
    const createObjectURL = vi.fn().mockReturnValueOnce('blob:stale-qr').mockReturnValueOnce('blob:fresh-qr')
    vi.stubGlobal('URL', { createObjectURL, revokeObjectURL: vi.fn() })

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/system/status') {
        return new Response(
          JSON.stringify(
            makeStatus({
              onebot: { configured: true, status: 'offline', ws_connections: 0, qr_available: true },
            }),
          ),
          { status: 200 },
        )
      }
      if (url === '/api/system/onebot-qrcode/refresh' && init?.method === 'POST') {
        refreshCalls += 1
        return new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47, 2]), {
          status: 200,
          headers: { 'Content-Type': 'image/png', 'X-QR-Updated-At': String(freshTs) },
        })
      }
      if (url.startsWith('/api/system/onebot-qrcode?')) {
        return new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47, 1]), {
          status: 200,
          headers: { 'Content-Type': 'image/png', 'X-QR-Updated-At': String(staleTs) },
        })
      }
      return new Response('{}', { status: 404 })
    })
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(SystemStatusBar, { attachTo: document.body })
    await flushPromises()
    await wrapper.get('[data-testid="system-status-trigger"]').trigger('click')
    await flushPromises()

    const overlay = document.body.querySelector<HTMLButtonElement>('[data-testid="onebot-qr-expired-overlay"]')
    expect(overlay).not.toBeNull()
    expect(overlay?.textContent).toContain('二维码已过期')

    overlay?.click()
    await flushPromises()

    expect(refreshCalls).toBe(1)
    expect(document.body.querySelector('[data-testid="onebot-qr-expired-overlay"]')).toBeNull()
    expect(document.body.querySelector<HTMLImageElement>('[data-testid="onebot-qr-image"]')?.src).toBe('blob:fresh-qr')
    wrapper.unmount()
  })
})
