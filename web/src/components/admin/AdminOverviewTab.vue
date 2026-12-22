<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminOverviewDTO, AdminTabId, SemanticJobMode } from '@/types/admin'

const emit = defineEmits<{
  navigate: [tab: AdminTabId]
  openDigest: []
}>()

const overview = ref<AdminOverviewDTO | null>(null)
const loading = ref(false)
const error = ref('')
const actionNotice = ref('')
const actionError = ref('')

const togglingPause = ref(false)
const togglingDigestSchedule = ref(false)
const backfilling = ref(false)
const triggeringSemantic = ref(false)
const confirmRebuildSemantic = ref(false)
const testingMail = ref(false)

const QR_VALID_MS = 115_000

const qrObjectUrl = ref<string | null>(null)
const qrUpdatedAtMs = ref<number | null>(null)
const qrLoading = ref(false)
const qrError = ref('')
const qrNowMs = ref(Date.now())

let pollTimer: ReturnType<typeof setInterval> | null = null
let qrClockTimer: ReturnType<typeof setInterval> | null = null

const isOneBotOffline = computed(() => {
  const s = overview.value?.system.onebot.status
  return s === 'offline' || s === 'unreachable'
})

const showQrCard = computed(() => Boolean(isOneBotOffline.value && overview.value?.system.onebot.qr_available))

const qrRemainingSeconds = computed(() => {
  if (!qrUpdatedAtMs.value) return null
  return Math.max(0, Math.ceil((qrUpdatedAtMs.value + QR_VALID_MS - qrNowMs.value) / 1000))
})

const qrExpired = computed(() => qrRemainingSeconds.value !== null && qrRemainingSeconds.value <= 0)

const cacheHitLabel = computed(() => {
  const rate = overview.value?.usage_7d.cache_hit_rate
  return typeof rate === 'number' ? `${Math.round(rate * 100)}%` : '—'
})

const isSemanticBusy = computed(() =>
  Boolean(
    overview.value?.semantic_job.running
    || overview.value?.semantic_job.external_running
    || overview.value?.system.semantic?.status === 'building',
  ),
)

const semanticRunningLabel = computed(() => {
  if (!overview.value?.semantic_job.running && isSemanticBusy.value) return '外部构建中…'
  const mode = overview.value?.semantic_job.mode
  if (mode === 'rebuild') return '全量重建中…'
  if (mode === 'resume') return '断点续建中…'
  return '增量更新中…'
})

const canResumeSemantic = computed(() => {
  const st = overview.value?.system.semantic?.status
  return st === 'partial' || st === 'failed'
})

const monitorSummary = computed(() => {
  const state = overview.value?.notifications.monitor_state
  if (!state || typeof state !== 'object') return null
  const lastChecked = typeof state.last_checked_at === 'string' ? state.last_checked_at : null
  const lastStatus = typeof state.last_status === 'string' ? state.last_status : null
  if (!lastChecked && !lastStatus) return null
  const statusText = lastStatus === 'online' ? '在线' : lastStatus ? '离线/异常' : '未知'
  const alerted = state.alert_sent_at ? ' · 已发离线告警' : ''
  return `${statusText}${alerted}${lastChecked ? `（${formatIsoShort(lastChecked)}）` : ''}`
})

const digestSummaryText = computed(() => {
  const d = overview.value?.digest
  if (!d) return '—'
  if (d.job.running || d.job.external_running) return '日报任务执行中…'
  const sched = d.schedule_paused ? '定时任务：已暂停拦截' : '定时任务：允许执行（需外部定时器启用）'
  if (!d.latest_run) return `${sched} · 暂无历史期数`
  const labels: Record<string, string> = {
    sent: '已发邮件',
    preview: '样稿',
    ready: '已生成待发',
    generation_failed: '生成失败',
    send_failed: '发送失败',
    send_not_submitted: '待发送',
    generating: '生成中断',
  }
  const st = labels[d.latest_run.status] ?? d.latest_run.status
  return `${sched} · 最近 ${d.latest_run.day}（${st}）`
})

function formatIsoShort(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

function formatTime(ms: number | null | undefined): string {
  if (!ms) return '—'
  const d = new Date(ms)
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

function formatClockSeconds(ms: number): string {
  return new Date(ms).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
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

function revokeQr(): void {
  stopQrClock()
  if (qrObjectUrl.value) {
    URL.revokeObjectURL(qrObjectUrl.value)
    qrObjectUrl.value = null
  }
  qrUpdatedAtMs.value = null
}

async function fetchQr(forceRefresh = false): Promise<void> {
  if (qrLoading.value) return
  qrLoading.value = true
  qrError.value = ''
  try {
    const endpoint = forceRefresh
      ? '/api/admin/onebot-qrcode/refresh'
      : `/api/admin/onebot-qrcode?t=${Date.now()}`
    const resp = await fetch(endpoint, {
      method: forceRefresh ? 'POST' : 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
    })
    if (!resp.ok) {
      let msg = `读取二维码失败（${resp.status}）`
      let errorCode = ''
      try {
        const body = await resp.json()
        if (typeof body?.detail === 'string') msg = body.detail
        else if (body?.detail) {
          if (body.detail.message) msg = String(body.detail.message)
          if (body.detail.error_code) errorCode = String(body.detail.error_code)
        }
      } catch {
        // ignore
      }
      if (resp.status === 409 && errorCode !== 'QR_REFRESH_IN_PROGRESS') {
        revokeQr()
        await refresh()
        return
      }
      qrError.value = msg
      return
    }
    const updated = Number(resp.headers.get('X-QR-Updated-At'))
    const blob = await resp.blob()
    revokeQr()
    qrUpdatedAtMs.value = Number.isFinite(updated) && updated > 0 ? updated : Date.now()
    qrObjectUrl.value = URL.createObjectURL(blob)
    startQrClock()
  } catch {
    qrError.value = '网络异常，无法拉取二维码'
  } finally {
    qrLoading.value = false
  }
}

function loadQr(): void {
  void fetchQr(false)
}

function refreshQr(): void {
  void fetchQr(true)
}

async function refresh(): Promise<void> {
  if (loading.value || togglingPause.value) return
  loading.value = true
  error.value = ''
  try {
    overview.value = await adminApi.overview()
    if (showQrCard.value && !qrObjectUrl.value && !qrLoading.value) {
      void loadQr()
    } else if (!showQrCard.value) {
      revokeQr()
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

async function toggleReplyPause(): Promise<void> {
  if (!overview.value || togglingPause.value) return
  togglingPause.value = true
  actionNotice.value = ''
  actionError.value = ''
  const nextPaused = !overview.value.config.onebot.reply_paused
  try {
    const saved = await adminApi.patchConfig({ onebot: { reply_paused: nextPaused } })
    overview.value.config = saved.config
    actionNotice.value = nextPaused ? '已全局暂停 QQ 群聊与私聊回复（实时采集继续运行）' : '已解除暂停，机器人将按各群和私聊权限回复'
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    togglingPause.value = false
  }
}

async function triggerBackfill(): Promise<void> {
  if (backfilling.value) return
  backfilling.value = true
  actionNotice.value = ''
  actionError.value = ''
  try {
    const res = await adminApi.triggerBackfill()
    actionNotice.value = `补采完成：检查 ${res.groups_checked} 群，新增 ${res.inserted} 条，重复 ${res.duplicate} 条`
    await refresh()
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    backfilling.value = false
  }
}

async function triggerSemanticUpdate(mode: SemanticJobMode = 'update'): Promise<void> {
  if (triggeringSemantic.value) return
  confirmRebuildSemantic.value = false
  triggeringSemantic.value = true
  actionNotice.value = ''
  actionError.value = ''
  const labels: Record<SemanticJobMode, string> = {
    update: '向量增量更新',
    rebuild: '向量全量重建',
    resume: '向量断点续建',
  }
  try {
    const res = await adminApi.triggerSemanticUpdate(mode)
    actionNotice.value = res.started ? `已启动后台${labels[mode]}，完成后将自动同步状态` : '向量索引任务已在运行中'
    await refresh()
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    triggeringSemantic.value = false
  }
}

async function toggleDigestSchedule(): Promise<void> {
  if (!overview.value?.digest || togglingDigestSchedule.value) return
  togglingDigestSchedule.value = true
  actionNotice.value = ''
  actionError.value = ''
  const nextPaused = !overview.value.digest.schedule_paused
  try {
    await adminApi.patchConfig({ digest: { schedule_paused: nextPaused } })
    overview.value.digest.schedule_paused = nextPaused
    actionNotice.value = nextPaused
      ? '已暂停放行定时日报（定时触发时将自动跳过，仍可随时手动生成）'
      : '已允许定时日报执行（若部署侧定时器已启用，到点将自动运行）'
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    togglingDigestSchedule.value = false
  }
}

async function sendTestMail(): Promise<void> {
  if (testingMail.value) return
  testingMail.value = true
  actionNotice.value = ''
  actionError.value = ''
  try {
    const res = await adminApi.sendTestMail()
    actionNotice.value = `测试邮件已提交至 ${res.recipient}`
    await refresh()
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
  } finally {
    testingMail.value = false
  }
}

onMounted(() => {
  void refresh()
  pollTimer = setInterval(() => {
    if (isOneBotOffline.value || isSemanticBusy.value) {
      void refresh()
    }
  }, 5000)
})

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  revokeQr()
})
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-overview">
    <div class="admin-section-head">
      <div>
        <h2>运行总览</h2>
        <p class="admin-subtitle">查看 QQ 连接、消息入库和索引进度。</p>
      </div>
      <div class="admin-actions-row">
        <button type="button" class="admin-btn secondary" @click="emit('navigate', 'models')">配置模型</button>
        <button type="button" class="admin-btn primary" @click="emit('navigate', 'groups')">管理 QQ 群</button>
        <button type="button" class="admin-btn ghost" :disabled="loading" @click="refresh">
          {{ loading ? '刷新中…' : '刷新状态' }}
        </button>
      </div>
    </div>

    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="actionError" class="admin-banner error" role="alert">{{ actionError }}</div>
    <div v-if="actionNotice" class="admin-banner success" role="status">{{ actionNotice }}</div>

    <div v-if="overview" class="admin-kpi-grid">
      <article class="admin-kpi-card">
        <div class="admin-kpi-label">NapCat 实时采集</div>
        <div class="admin-kpi-value" :class="{ 'is-danger': isOneBotOffline, 'is-accent': overview.system.onebot.status === 'online' }">
          {{
            overview.system.onebot.status === 'online'
              ? '在线'
              : overview.system.onebot.status === 'offline'
                ? '已断开'
                : overview.system.onebot.status === 'unreachable'
                  ? '无响应'
                  : '未配置监测'
          }}
        </div>
        <div class="admin-kpi-meta">
          WS {{ overview.system.onebot.ws_connections }} · 累计入库 {{ (overview.system.onebot.inserted ?? 0).toLocaleString('zh-CN') }} 条
        </div>
      </article>

      <article class="admin-kpi-card">
        <div class="admin-kpi-label">今日入库消息</div>
        <div class="admin-kpi-value">
          +{{ (overview.system.database.today_message_count ?? 0).toLocaleString('zh-CN') }}
        </div>
        <div class="admin-kpi-meta">
          最近入库 {{ formatTime(overview.system.database.latest_message_timestamp_ms) }} · 共 {{ (overview.system.database.message_count ?? 0).toLocaleString('zh-CN') }} 条 · {{ overview.system.database.session_count ?? 0 }} 群
        </div>
      </article>

      <article class="admin-kpi-card">
        <div class="admin-kpi-label">向量索引状态</div>
        <div
          class="admin-kpi-value"
          :class="{
            'is-danger': Boolean(overview.system.semantic?.last_error) || overview.system.semantic?.status === 'failed',
            'is-accent': !overview.semantic_job.running && overview.system.semantic?.status === 'completed' && !overview.system.semantic?.last_error,
          }"
        >
          {{
            overview.semantic_job.running
              ? '更新中…'
              : overview.system.semantic?.status === 'building'
                ? '构建中'
                : overview.system.semantic?.status === 'completed'
                  ? '已同步'
                  : overview.system.semantic?.lag_messages
                    ? `滞后 ${overview.system.semantic.lag_messages.toLocaleString('zh-CN')}`
                    : overview.system.semantic?.status === 'missing'
                      ? '未建立'
                      : overview.system.semantic?.status === 'stale'
                        ? '待同步'
                        : overview.system.semantic?.status === 'failed'
                          ? '异常'
                          : overview.system.semantic?.status === 'partial'
                            ? '部分完成'
                            : '未建立'
          }}
        </div>
        <div class="admin-kpi-meta" :title="overview.system.semantic?.last_error || undefined">
          <template v-if="overview.system.semantic?.last_error">
            上次更新失败 · {{ formatTime(overview.system.semantic.updated_at) }}
          </template>
          <template v-else-if="overview.system.semantic?.status === 'building'">
            构建进度更新 {{ formatTime(overview.system.semantic.updated_at) }}
          </template>
          <template v-else-if="overview.system.semantic?.status === 'failed'">
            更新异常 · {{ formatTime(overview.system.semantic.updated_at) }}
          </template>
          <template v-else-if="overview.system.semantic?.updated_at && overview.system.semantic.status !== 'missing'">
            索引更新 {{ formatTime(overview.system.semantic.updated_at) }}
          </template>
          <template v-else>
            尚未建立向量索引
          </template>
        </div>
      </article>

      <article class="admin-kpi-card">
        <div class="admin-kpi-label">近 7 日查询</div>
        <div class="admin-kpi-value">{{ (overview.usage_7d.queries ?? 0).toLocaleString('zh-CN') }}</div>
        <div class="admin-kpi-meta">
          失败 {{ overview.usage_7d.errors ?? 0 }} · Cache 命中 {{ cacheHitLabel }}
        </div>
      </article>
    </div>

    <div v-if="overview" class="admin-two-col">
      <!-- NapCat 运维与扫码 -->
      <article class="admin-card">
        <div class="admin-card-head">
          <h3>NapCat 采集与机器人开关</h3>
          <span class="admin-pill" :class="overview.config.onebot.reply_paused ? 'danger' : 'accent'">
            {{ overview.config.onebot.reply_paused ? 'QQ 回复已暂停' : '未暂停回复' }}
          </span>
        </div>

        <dl class="admin-kv-list">
          <div>
            <dt>Web 查询模型</dt>
            <dd>{{ overview.effective_models.web.status === 'ready' ? overview.effective_models.web.model : '请配置模型' }}</dd>
          </div>
          <div>
            <dt>QQ 机器人模型</dt>
            <dd>{{ overview.effective_models.onebot.status === 'ready' ? overview.effective_models.onebot.model : '请配置模型' }}</dd>
          </div>
          <div v-if="overview.effective_models.digest">
            <dt>每日日报模型</dt>
            <dd>{{ overview.effective_models.digest.status === 'ready' ? overview.effective_models.digest.model : '请配置模型' }}</dd>
          </div>
          <div>
            <dt>最近断线补漏</dt>
            <dd>
              {{
                overview.system.onebot.last_backfill_at
                  ? `${formatTime(overview.system.onebot.last_backfill_at)}（累计 +${overview.system.onebot.backfill_inserted ?? 0} 条）`
                  : '暂无记录'
              }}
            </dd>
          </div>
          <div>
            <dt>群聊策略版本</dt>
            <dd>v{{ overview.config.version }} {{ overview.config.updated_at ? `· ${overview.config.updated_at}` : '（默认）' }}</dd>
          </div>
        </dl>

        <div class="admin-actions-row">
          <button
            type="button"
            class="admin-btn"
            :class="overview.config.onebot.reply_paused ? 'primary' : 'danger-outline'"
            :disabled="loading || togglingPause"
            data-testid="admin-toggle-pause"
            @click="toggleReplyPause"
          >
            {{ overview.config.onebot.reply_paused ? '恢复 QQ 自动回复' : '一键暂停 QQ 回复' }}
          </button>
          <button
            type="button"
            class="admin-btn secondary"
            :disabled="backfilling || overview.system.onebot.status !== 'online'"
            data-testid="admin-trigger-backfill"
            @click="triggerBackfill"
          >
            {{ backfilling ? '补采中…' : '立即手动补采' }}
          </button>
          <button type="button" class="admin-btn ghost" @click="emit('navigate', 'groups')">
            管理群权限 →
          </button>
        </div>

        <div v-if="showQrCard" class="admin-qr-box" data-testid="admin-overview-qr">
          <div class="admin-qr-head">
            <strong>NapCat 断线扫码重连</strong>
            <button
              type="button"
              class="admin-btn ghost small"
              :disabled="qrLoading"
              data-testid="admin-qr-refresh"
              @click="refreshQr"
            >
              {{ qrLoading ? '生成中…' : '重新生成二维码' }}
            </button>
          </div>
          <div class="admin-qr-body" :class="{ 'is-expired': qrExpired }">
            <img v-if="qrObjectUrl" :src="qrObjectUrl" alt="NapCat 登录二维码" class="admin-qr-img" />
            <div v-else class="admin-muted">{{ qrLoading ? '正在获取二维码…' : (qrError || '二维码暂不可用') }}</div>
            <button
              v-if="qrObjectUrl && qrExpired"
              type="button"
              class="admin-qr-expired-overlay"
              :disabled="qrLoading"
              data-testid="admin-qr-expired-overlay"
              @click="refreshQr"
            >
              <span>二维码已过期</span>
              <span class="admin-qr-expired-cta">{{ qrLoading ? '生成中…' : '点击重新生成' }}</span>
            </button>
          </div>
          <p v-if="qrError && qrObjectUrl" class="admin-qr-error" role="alert">{{ qrError }}</p>
          <p class="admin-hint" :class="{ 'is-danger': qrExpired }">
            <template v-if="qrUpdatedAtMs && qrExpired">
              生成于 {{ formatClockSeconds(qrUpdatedAtMs) }} · 已超过有效期，请点击「重新生成二维码」后再扫码。
            </template>
            <template v-else-if="qrUpdatedAtMs && qrRemainingSeconds !== null">
              生成于 {{ formatClockSeconds(qrUpdatedAtMs) }} · 剩余约 {{ qrRemainingSeconds }} 秒 · 扫码确认后页面每 5 秒自动检测上线并补漏。
            </template>
            <template v-else>
              手机 QQ 扫码确认后，页面每 5 秒自动检测上线并触发补漏。
            </template>
          </p>
        </div>
      </article>

      <!-- 索引与邮件告警运维 -->
      <article class="admin-card">
        <div class="admin-card-head">
          <h3>索引同步与邮件通知</h3>
        </div>

        <dl class="admin-kv-list">
          <div>
            <dt>向量索引任务</dt>
            <dd>
              <template v-if="overview.semantic_job.running">{{ semanticRunningLabel }}</template>
              <template v-else-if="overview.system.semantic?.status === 'building'">
                外部构建执行中（最近进度 {{ formatTime(overview.system.semantic.updated_at) }}）
              </template>
              <template v-else-if="overview.semantic_job.last_error || overview.system.semantic?.last_error">
                <span class="is-danger">{{ overview.semantic_job.last_error || overview.system.semantic?.last_error }}</span>
              </template>
              <template v-else-if="overview.system.semantic?.status === 'failed'">
                <span class="is-danger">上次构建异常（{{ formatTime(overview.system.semantic.updated_at) }}）</span>
              </template>
              <template v-else-if="overview.semantic_job.last_finished_at_ms">
                上次完成于 {{ formatTime(overview.semantic_job.last_finished_at_ms) }}
              </template>
              <template v-else-if="overview.system.semantic?.updated_at && overview.system.semantic.status !== 'missing'">
                最近同步于 {{ formatTime(overview.system.semantic.updated_at) }}
              </template>
              <template v-else>空闲（由定时任务或手动触发）</template>
            </dd>
          </div>
          <div v-if="overview.digest">
            <dt>每日精选日报</dt>
            <dd>{{ digestSummaryText }}</dd>
          </div>
          <div>
            <dt>SMTP 告警/晚报</dt>
            <dd>
              <template v-if="overview.notifications.mail_configured">
                已配置 · 收件 {{ overview.notifications.recipient }}（{{ overview.notifications.smtp_host }}）
              </template>
              <template v-else>未配置（{{ overview.notifications.mail_error || '缺少 .env.alert / .env.digest' }}）</template>
            </dd>
          </div>
          <div v-if="monitorSummary">
            <dt>掉线巡检</dt>
            <dd>{{ monitorSummary }}</dd>
          </div>
          <div v-if="overview.web_search">
            <dt>联网检索</dt>
            <dd>{{ overview.web_search.available ? 'TinyFish 已就绪' : '未配置（需配置 TINYFISH_API_KEY）' }}</dd>
          </div>
        </dl>

        <div class="admin-actions-row">
          <button
            type="button"
            class="admin-btn secondary"
            :disabled="triggeringSemantic || isSemanticBusy"
            data-testid="admin-trigger-semantic"
            @click="triggerSemanticUpdate('update')"
          >
            {{ isSemanticBusy ? semanticRunningLabel : '立即增量更新向量索引' }}
          </button>
          <button
            v-if="canResumeSemantic"
            type="button"
            class="admin-btn secondary"
            :disabled="triggeringSemantic || isSemanticBusy"
            data-testid="admin-trigger-semantic-resume"
            @click="triggerSemanticUpdate('resume')"
          >
            断点续建
          </button>
          <button
            v-if="!confirmRebuildSemantic"
            type="button"
            class="admin-btn ghost"
            :disabled="triggeringSemantic || isSemanticBusy"
            data-testid="admin-trigger-semantic-rebuild"
            @click="confirmRebuildSemantic = true"
          >
            全量重建索引
          </button>
          <template v-else>
            <button
              type="button"
              class="admin-btn danger-outline"
              :disabled="triggeringSemantic || isSemanticBusy"
              data-testid="admin-confirm-semantic-rebuild"
              @click="triggerSemanticUpdate('rebuild')"
            >
              确认全量重建
            </button>
            <button
              type="button"
              class="admin-btn ghost"
              @click="confirmRebuildSemantic = false"
            >
              取消
            </button>
          </template>
          <button
            type="button"
            class="admin-btn secondary"
            :disabled="testingMail || !overview.notifications.mail_configured"
            data-testid="admin-send-test-mail"
            @click="sendTestMail"
          >
            {{ testingMail ? '发送中…' : '发送测试告警邮件' }}
          </button>
        </div>

        <div v-if="overview.digest" class="admin-actions-row">
          <button
            type="button"
            class="admin-btn secondary"
            data-testid="admin-open-digest"
            @click="emit('openDigest')"
          >
            前往日报（手动生成 / 续跑）→
          </button>
          <button
            type="button"
            class="admin-btn ghost"
            :disabled="togglingDigestSchedule"
            title="控制应用层是否放行定时触发；自动运行还需部署侧定时器已启用"
            data-testid="admin-toggle-digest-schedule"
            @click="toggleDigestSchedule"
          >
            {{ overview.digest.schedule_paused ? '恢复定时放行' : '暂停定时放行' }}
          </button>
        </div>

        <div class="admin-subblock">
          <div class="admin-subblock-head">
            <span>最近系统事件</span>
            <button type="button" class="admin-btn ghost small" @click="emit('navigate', 'logs')">查看全部 →</button>
          </div>
          <ul v-if="overview.recent_events.length" class="admin-event-mini-list">
            <li v-for="ev in overview.recent_events.slice(0, 5)" :key="ev.event_id">
              <span class="admin-event-dot" :class="ev.level" />
              <span class="admin-event-msg">{{ ev.message }}</span>
              <span class="admin-event-time">{{ formatTime(ev.created_at_ms) }}</span>
            </li>
          </ul>
          <p v-else class="admin-muted">暂无系统事件记录。</p>
        </div>
      </article>
    </div>
  </section>
</template>
