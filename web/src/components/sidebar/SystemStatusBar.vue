<script setup lang="ts">
/**
 * 侧栏底部极简系统状态条与弹出详情卡片：
 * 展示实时采集状态（NapCat WS 在线/断开）、今日新增消息数、最近入库时间与索引同步状态；
 * 当 NapCat 掉线且服务端配置了二维码只读源时，在弹层内直接提供扫码重连与自动恢复检测。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useEventListener } from '@vueuse/core'
import { api } from '@/api/client'
import type { SystemStatusDTO } from '@/types/contracts'

const emit = defineEmits<{
  'status-change': [status: SystemStatusDTO | null]
}>()

const QR_VALID_MS = 115_000

const status = ref<SystemStatusDTO | null>(null)
const loading = ref(false)
const loadError = ref('')
const open = ref(false)
const qrObjectUrl = ref<string | null>(null)
const qrUpdatedAtMs = ref<number | null>(null)
const qrLoading = ref(false)
const qrError = ref('')
const qrNowMs = ref(Date.now())
const justReconnected = ref(false)

let normalPollTimer: ReturnType<typeof setInterval> | null = null
let fastPollTimer: ReturnType<typeof setInterval> | null = null
let qrClockTimer: ReturnType<typeof setInterval> | null = null
let reconnectNoticeTimer: ReturnType<typeof setTimeout> | null = null

const isOfflineAlert = computed(() => {
  const state = status.value?.onebot.status
  return state === 'offline' || state === 'unreachable'
})

const showQrSection = computed(() => Boolean(open.value && isOfflineAlert.value && status.value?.onebot.qr_available))

const qrRemainingSeconds = computed(() => {
  if (!qrUpdatedAtMs.value) return null
  return Math.max(0, Math.ceil((qrUpdatedAtMs.value + QR_VALID_MS - qrNowMs.value) / 1000))
})

const qrExpired = computed(() => qrRemainingSeconds.value !== null && qrRemainingSeconds.value <= 0)

const dotClass = computed(() => {
  if (!status.value) return 'muted'
  const ob = status.value.onebot.status
  if (ob === 'online') return 'online'
  if (ob === 'offline' || ob === 'unreachable') return 'offline'
  return status.value.database.status === 'ready' ? 'online' : 'offline'
})

const todayCountLabel = computed(() => {
  const count = status.value?.database.today_message_count
  if (count === null || count === undefined) return ''
  return `今日 +${count.toLocaleString('zh-CN')}`
})

const summaryTitle = computed(() => {
  if (loadError.value && !status.value) return '状态获取失败'
  if (!status.value) return '读取状态中…'
  const ob = status.value.onebot
  if (ob.status === 'offline' || ob.status === 'unreachable') {
    return ob.qr_available ? '采集已断开 · 点击扫码' : '采集已断开'
  }
  if (ob.status === 'online') {
    return todayCountLabel.value ? `实时在线 · ${todayCountLabel.value}` : '实时在线'
  }
  if (todayCountLabel.value) return todayCountLabel.value
  const total = status.value.database.message_count
  return total !== null ? `已收录 ${total.toLocaleString('zh-CN')} 条` : '本地工作空间'
})

const summarySubtext = computed(() => {
  if (!status.value) return ''
  const latest = status.value.database.latest_message_timestamp_ms
  if (isOfflineAlert.value && todayCountLabel.value) {
    return latest ? `${todayCountLabel.value} · 最后 ${formatClock(latest)}` : todayCountLabel.value
  }
  if (latest) return `最近 ${formatRelativeTime(latest, status.value.checked_at_ms)}`
  return ''
})

const onebotDetailText = computed(() => {
  const ob = status.value?.onebot
  if (!ob) return '—'
  if (ob.status === 'online') return `NapCat 在线（WS ${ob.ws_connections}）`
  if (ob.status === 'offline') return '已断开（需重新扫码）'
  if (ob.status === 'unreachable') return '接收服务无响应'
  return '未配置实时状态监测'
})

const semanticDetailText = computed(() => {
  const sem = status.value?.semantic
  if (!sem || sem.status === 'missing') return '词法实时 · 未建立向量索引'
  if (sem.status === 'completed') return '词法实时 · 向量已同步'
  if (sem.status === 'building') return '词法实时 · 向量构建中'
  if (sem.lag_messages && sem.lag_messages > 0) {
    const base = `词法实时 · 向量滞后 ${sem.lag_messages.toLocaleString('zh-CN')} 条`
    return sem.last_error ? `${base}（上次更新失败）` : base
  }
  if (sem.status === 'stale') return sem.last_error ? '词法实时 · 向量更新失败' : '词法实时 · 向量待同步'
  if (sem.status === 'failed') return '词法实时 · 向量更新异常'
  return '词法实时 · 向量需重建'
})

const backfillDetailText = computed(() => {
  const ob = status.value?.onebot
  if (!ob || (!ob.backfill_inserted && !ob.last_backfill_at)) return ''
  const count = ob.backfill_inserted ?? 0
  const timeText = ob.last_backfill_at ? ` · ${formatClock(ob.last_backfill_at)}` : ''
  return `累计补入 ${count.toLocaleString('zh-CN')} 条${timeText}`
})

function formatClock(timestampMs: number): string {
  const date = new Date(timestampMs)
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

function formatClockSeconds(timestampMs: number): string {
  const date = new Date(timestampMs)
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

function formatDateTime(timestampMs: number): string {
  const date = new Date(timestampMs)
  const now = new Date(status.value?.checked_at_ms ?? Date.now())
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  if (sameDay) return `今天 ${formatClock(timestampMs)}`
  if (date.getFullYear() === now.getFullYear()) {
    return `${date.getMonth() + 1}/${date.getDate()} ${formatClock(timestampMs)}`
  }
  return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()} ${formatClock(timestampMs)}`
}

function isRecentRelative(timestampMs: number, nowMs: number): boolean {
  return Math.max(0, nowMs - timestampMs) <= 30 * 86_400_000
}

function formatRelativeTime(timestampMs: number, nowMs: number): string {
  const diffSec = Math.max(0, Math.floor((nowMs - timestampMs) / 1000))
  if (diffSec < 60) return '刚刚'
  const diffMin = Math.floor(diffSec / 60)
  if (diffMin < 60) return `${diffMin} 分钟前`
  const diffHour = Math.floor(diffMin / 60)
  if (diffHour < 24) return `${diffHour} 小时前`
  const diffDays = Math.floor(diffHour / 24)
  if (diffDays <= 30) return `${diffDays} 天前`
  const date = new Date(timestampMs)
  return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()}`
}

function stopQrClock(): void {
  if (qrClockTimer !== null) {
    clearInterval(qrClockTimer)
    qrClockTimer = null
  }
}

function startQrClock(): void {
  qrNowMs.value = Date.now()
  if (qrClockTimer === null) {
    qrClockTimer = setInterval(() => {
      qrNowMs.value = Date.now()
    }, 1000)
  }
}

function revokeQrUrl(): void {
  stopQrClock()
  if (qrObjectUrl.value) {
    URL.revokeObjectURL(qrObjectUrl.value)
    qrObjectUrl.value = null
  }
  qrUpdatedAtMs.value = null
}

async function fetchQrCode(forceRefresh = false): Promise<void> {
  if (qrLoading.value) return
  qrLoading.value = true
  qrError.value = ''
  try {
    const endpoint = forceRefresh
      ? '/api/system/onebot-qrcode/refresh'
      : `/api/system/onebot-qrcode?t=${Date.now()}`
    const response = await fetch(endpoint, {
      method: forceRefresh ? 'POST' : 'GET',
      cache: 'no-store',
    })
    if (!response.ok) {
      let message = `二维码加载失败（${response.status}）`
      let errorCode = ''
      try {
        const body = (await response.json()) as { detail?: { message?: string; error_code?: string } | string }
        if (typeof body.detail === 'string') message = body.detail
        else if (body.detail) {
          if (body.detail.message) message = body.detail.message
          if (body.detail.error_code) errorCode = body.detail.error_code
        }
      } catch {
        // 保留状态码提示
      }
      if (response.status === 409 && errorCode !== 'QR_REFRESH_IN_PROGRESS') {
        revokeQrUrl()
        await refreshStatus()
        return
      }
      qrError.value = message
      return
    }
    const blob = await response.blob()
    revokeQrUrl()
    qrObjectUrl.value = URL.createObjectURL(blob)
    const updatedHeader = response.headers.get('X-QR-Updated-At')
    qrUpdatedAtMs.value = updatedHeader && /^\d+$/.test(updatedHeader) ? Number(updatedHeader) : Date.now()
    startQrClock()
  } catch (error) {
    qrError.value = error instanceof Error ? error.message : '网络异常，无法读取二维码'
  } finally {
    qrLoading.value = false
  }
}

function loadQrCode(): void {
  void fetchQrCode(false)
}

function refreshQrCode(): void {
  void fetchQrCode(true)
}

async function refreshStatus(options?: { silent?: boolean }): Promise<void> {
  if (typeof api.systemStatus !== 'function') return
  if (!options?.silent) loading.value = true
  loadError.value = ''
  const previousOffline = isOfflineAlert.value
  try {
    const next = await api.systemStatus()
    status.value = next
    emit('status-change', next)
    if (previousOffline && next.onebot.status === 'online') {
      revokeQrUrl()
      justReconnected.value = true
      if (reconnectNoticeTimer !== null) clearTimeout(reconnectNoticeTimer)
      reconnectNoticeTimer = setTimeout(() => {
        justReconnected.value = false
        reconnectNoticeTimer = null
      }, 6000)
    }
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : '无法获取运行状态'
  } finally {
    if (!options?.silent) loading.value = false
  }
}

function openPanel(): void {
  open.value = true
  void refreshStatus()
}

function togglePanel(): void {
  open.value = !open.value
  if (open.value) void refreshStatus()
}

function closePanel(): void {
  open.value = false
}

watch(showQrSection, (visible) => {
  if (visible) {
    void loadQrCode()
    if (fastPollTimer === null) {
      fastPollTimer = setInterval(() => {
        if (!document.hidden) void refreshStatus({ silent: true })
      }, 5000)
    }
  } else {
    if (fastPollTimer !== null) {
      clearInterval(fastPollTimer)
      fastPollTimer = null
    }
    if (!isOfflineAlert.value) revokeQrUrl()
  }
})

useEventListener(window, 'keydown', (event: KeyboardEvent) => {
  if (event.key === 'Escape' && open.value) {
    event.preventDefault()
    closePanel()
  }
})

onMounted(() => {
  void refreshStatus()
  normalPollTimer = setInterval(() => {
    if (!document.hidden) void refreshStatus({ silent: true })
  }, 60_000)
})

onBeforeUnmount(() => {
  if (normalPollTimer !== null) clearInterval(normalPollTimer)
  if (fastPollTimer !== null) clearInterval(fastPollTimer)
  if (reconnectNoticeTimer !== null) clearTimeout(reconnectNoticeTimer)
  revokeQrUrl()
})

defineExpose({ openPanel, refreshStatus })
</script>

<template>
  <div class="system-status-bar" data-testid="system-status-bar">
    <button
      type="button"
      class="system-status-trigger"
      :class="{ 'is-offline': isOfflineAlert, 'is-open': open }"
      :aria-expanded="open"
      data-testid="system-status-trigger"
      @click="togglePanel"
    >
      <span class="system-dot" :class="dotClass" aria-hidden="true" />
      <span class="system-status-copy">
        <span class="system-status-main truncate">{{ summaryTitle }}</span>
        <span v-if="summarySubtext" class="system-status-sub truncate">{{ summarySubtext }}</span>
      </span>
      <svg class="system-status-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <path d="m4.5 9.5 3.5-3.5 3.5 3.5" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
    </button>

    <Teleport to="body">
      <div v-if="open" class="system-status-backdrop" @click="closePanel" />
      <div
        v-if="open"
        class="system-status-popover"
        role="dialog"
        aria-modal="true"
        aria-label="系统运行状态"
        data-testid="system-status-popover"
      >
        <header class="system-popover-header">
          <div class="system-popover-title">
            <span class="system-dot" :class="dotClass" aria-hidden="true" />
            <span>系统运行状态</span>
          </div>
          <div class="system-popover-actions">
            <button
              type="button"
              class="system-icon-btn"
              :disabled="loading"
              aria-label="刷新运行状态"
              title="刷新状态"
              data-testid="system-status-refresh"
              @click="refreshStatus()"
            >
              <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" :class="{ 'animate-spin': loading }" aria-hidden="true">
                <path d="M16 10a6 6 0 1 1-1.6-4.1M16 4v3.2h-3.2" stroke-linecap="round" stroke-linejoin="round" />
              </svg>
            </button>
            <button
              type="button"
              class="system-icon-btn"
              aria-label="关闭状态卡片"
              title="关闭"
              @click="closePanel"
            >
              ×
            </button>
          </div>
        </header>

        <div v-if="justReconnected" class="system-reconnected-banner" role="status">
          NapCat 已重新上线，系统正在后台自动补拉断线期间的消息。
        </div>
        <div v-else-if="loadError" class="system-error-banner" role="alert">
          {{ loadError }}
        </div>

        <dl v-if="status" class="system-metrics">
          <div class="system-metric-row">
            <dt>实时采集</dt>
            <dd :class="{ 'text-danger': isOfflineAlert, 'text-accent': status.onebot.status === 'online' }">
              {{ onebotDetailText }}
            </dd>
          </div>
          <div class="system-metric-row">
            <dt>今日新增</dt>
            <dd>
              <strong>{{ status.database.today_message_count !== null ? `+${status.database.today_message_count.toLocaleString('zh-CN')} 条` : '—' }}</strong>
              <span v-if="status.database.message_count !== null" class="system-metric-note">
                共 {{ status.database.message_count.toLocaleString('zh-CN') }} 条 · {{ status.database.session_count ?? 0 }} 群
              </span>
            </dd>
          </div>
          <div class="system-metric-row">
            <dt>最近入库</dt>
            <dd>
              <template v-if="status.database.latest_message_timestamp_ms">
                {{ formatDateTime(status.database.latest_message_timestamp_ms) }}
                <span
                  v-if="isRecentRelative(status.database.latest_message_timestamp_ms, status.checked_at_ms)"
                  class="system-metric-note"
                >
                  （{{ formatRelativeTime(status.database.latest_message_timestamp_ms, status.checked_at_ms) }}）
                </span>
              </template>
              <template v-else>暂无记录</template>
            </dd>
          </div>
          <div class="system-metric-row">
            <dt>索引状态</dt>
            <dd>{{ semanticDetailText }}</dd>
          </div>
          <div v-if="backfillDetailText" class="system-metric-row">
            <dt>断线补漏</dt>
            <dd>{{ backfillDetailText }}</dd>
          </div>
        </dl>

        <section v-if="showQrSection" class="system-qr-section" data-testid="onebot-qr-section">
          <div class="system-qr-head">
            <span>QQ 小号扫码重连</span>
            <button
              type="button"
              class="system-qr-refresh"
              :disabled="qrLoading"
              data-testid="onebot-qr-refresh"
              @click="refreshQrCode"
            >
              {{ qrLoading ? '生成中…' : '重新生成二维码' }}
            </button>
          </div>
          <div class="system-qr-frame" :class="{ 'is-expired': qrExpired }">
            <img
              v-if="qrObjectUrl"
              :src="qrObjectUrl"
              alt="NapCat QQ 登录二维码"
              class="system-qr-image"
              data-testid="onebot-qr-image"
            />
            <div v-else-if="qrLoading" class="system-qr-placeholder">正在拉取最新二维码…</div>
            <div v-else class="system-qr-placeholder text-danger">{{ qrError || '暂无可用二维码' }}</div>
            <button
              v-if="qrObjectUrl && qrExpired"
              type="button"
              class="system-qr-expired-overlay"
              :disabled="qrLoading"
              data-testid="onebot-qr-expired-overlay"
              @click="refreshQrCode"
            >
              <span>二维码已过期</span>
              <span class="system-qr-expired-cta">{{ qrLoading ? '生成中…' : '点击重新生成' }}</span>
            </button>
          </div>
          <p v-if="qrError && qrObjectUrl" class="system-qr-error" role="alert">{{ qrError }}</p>
          <p class="system-qr-hint" :class="{ 'text-danger': qrExpired }">
            <template v-if="qrUpdatedAtMs && qrExpired">
              生成于 {{ formatClockSeconds(qrUpdatedAtMs) }} · 已超过有效期，请重新生成后再扫码
            </template>
            <template v-else-if="qrUpdatedAtMs && qrRemainingSeconds !== null">
              生成于 {{ formatClockSeconds(qrUpdatedAtMs) }} · 剩余约 {{ qrRemainingSeconds }} 秒 · 扫码确认后自动上线补漏
            </template>
            <template v-else>
              扫码确认后将自动检测上线并补漏
            </template>
          </p>
        </section>
      </div>
    </Teleport>
  </div>
</template>
