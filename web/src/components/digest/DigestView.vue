<script setup lang="ts">
/**
 * 每日精选日报视图：支持浏览往期日报、置顶资源链接、展开原话与一键追问，
 * 同时集成后台日报控制栏（立即生成预览、正式生成并发送、每晚自动开关、运行进度与断点续跑/补发邮件）。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useEventListener } from '@vueuse/core'
import { adminApi } from '@/api/admin'
import { api } from '@/api/client'
import type { AdminDigestRunDTO, AdminDigestStatusDTO } from '@/types/admin'
import type { DigestDetailDTO, DigestSummaryDTO, DigestTopicItemDTO } from '@/types/contracts'
import { isDigestUrl, readDigestIdFromUrl, writeDigestUrl } from '@/utils/url'
import { splitParagraphsWithSpeakers, splitSpeakerMentions } from '@/utils/markdown'

const emit = defineEmits<{
  exit: []
  ask: [payload: { sessionId: string | null; prompt: string }]
  openAdmin: [tab?: 'overview' | 'models' | 'groups']
}>()

const summaries = ref<DigestSummaryDTO[]>([])
const loadingList = ref(false)
const listError = ref('')
const selectedRunId = ref<string | null>(readDigestIdFromUrl())
const detail = ref<DigestDetailDTO | null>(null)
const loadingDetail = ref(false)
const detailError = ref('')

const activeCategory = ref<string>('all')
const searchQuery = ref('')

// 日报任务控制面状态（仅管理员已鉴权时启用）
const opsAllowed = ref(false)
const opsNeedsLogin = ref(false)
const opsStatus = ref<AdminDigestStatusDTO | null>(null)
const opsBusy = ref(false)
const opsNotice = ref('')
const opsError = ref('')
const targetDate = ref('')
const showRunsPanel = ref(false)
const showPrefsPanel = ref(false)
const prefsDraft = ref('')
const savedPreferences = ref('')
const savingPrefs = ref(false)
const togglingSchedule = ref(false)

let detailSeq = 0
let pollTimer: ReturnType<typeof setInterval> | null = null
let elapsedTimer: ReturnType<typeof setInterval> | null = null
let runningSource: 'local' | 'external' | null = null
let externalRunSnapshots: Map<string, string> | null = null
const nowMs = ref(Date.now())

function snapshotFormalRuns(runs: AdminDigestRunDTO[]): Map<string, string> {
  const map = new Map<string, string>()
  for (const r of runs) {
    if (r.kind === 'formal') map.set(r.run_id, `${r.status}|${r.last_error ?? ''}|${r.sent_at ?? ''}`)
  }
  return map
}

const categoryOptions = [
  { id: 'all', label: '全部' },
  { id: 'tools', label: '项目与资料' },
  { id: 'practice', label: '实操与踩坑' },
  { id: 'career', label: '招聘与面试' },
  { id: 'discussion', label: '方法讨论' },
]

const isLocalJobBusy = computed(() => Boolean(opsStatus.value?.job.running))

const isJobBusy = computed(() =>
  Boolean(opsStatus.value?.job.running || opsStatus.value?.job.external_running),
)

const actionableRuns = computed<AdminDigestRunDTO[]>(() =>
  (opsStatus.value?.runs ?? []).filter((r) => r.can_resume || r.can_send),
)

const latestActionableRun = computed<AdminDigestRunDTO | null>(() => actionableRuns.value[0] ?? null)

const hasCustomPrefs = computed(() => savedPreferences.value.trim().length > 0)
const prefsDirty = computed(() => prefsDraft.value.trim() !== savedPreferences.value.trim())

const effectiveModelLabel = computed(() => {
  const eff = opsStatus.value?.effective_model
  if (!eff || eff.status !== 'ready') return '未配置可用模型'
  return eff.profile_id && eff.model && eff.profile_id !== eff.model
    ? `${eff.profile_id} (${eff.model})`
    : (eff.model || eff.profile_id || '已就绪')
})

const jobProgress = computed(() =>
  opsStatus.value?.job.running ? (opsStatus.value.job.progress ?? null) : null,
)

const progressPercent = computed<number | null>(() => {
  const p = jobProgress.value
  if (!p || !Number.isFinite(p.total) || p.total <= 0) return null
  const clamped = Math.max(0, Math.min(p.completed, p.total))
  return Math.round((clamped / p.total) * 100)
})

const progressFillStyle = computed<Record<string, string> | undefined>(() => {
  if (progressPercent.value === null || progressPercent.value <= 0) return undefined
  return { width: `${progressPercent.value}%` }
})

const progressStageHint = computed(() => {
  const p = jobProgress.value
  if (!p) return ''
  const parts: string[] = []
  if (p.batch_count && p.batch_count > 0) {
    if (p.phase === 'synthesis') {
      parts.push(`全部分批（${p.batch_count} 批）已读完，正在综合成稿`)
    } else if (p.phase === 'finalizing') {
      parts.push(`共 ${p.batch_count} 批，正在排版落盘`)
    } else if (p.phase === 'sending') {
      parts.push('正文已生成，正在推送邮件')
    } else {
      parts.push(`批次 ${Math.min(p.batch_index || 0, p.batch_count)} / ${p.batch_count}`)
    }
  }
  if (p.reused_batches && p.reused_batches > 0) {
    parts.push(`已复用 ${p.reused_batches} 批`)
  }
  return parts.join(' · ')
})

const elapsedText = computed(() => {
  const started = opsStatus.value?.job.started_at_ms
  if (!opsStatus.value?.job.running || !started) return ''
  const totalSec = Math.max(0, Math.floor((nowMs.value - started) / 1000))
  const mins = Math.floor(totalSec / 60)
  const secs = totalSec % 60
  return mins > 0 ? `${mins} 分 ${secs} 秒` : `${secs} 秒`
})

const runningBannerText = computed(() => {
  const job = opsStatus.value?.job
  if (!job) return ''
  if (job.external_running) return '检测到外部定时任务或命令行正在运行日报，完成后将自动同步列表…'
  if (job.progress?.message) return job.progress.message
  const labels: Record<string, string> = {
    preview: '正在后台生成日报预览（不发送邮件）',
    run: '正在后台生成正式日报并准备推送邮件',
    resume: '正在断点续跑未完成的日报并准备推送邮件',
    send: '正在补发日报邮件',
  }
  return `${labels[job.action ?? ''] ?? '日报任务执行中'}，请稍候…`
})

const filteredItems = computed<DigestTopicItemDTO[]>(() => {
  const items = detail.value?.items ?? []
  const term = searchQuery.value.trim().toLocaleLowerCase()
  return items.filter((item) => {
    if (activeCategory.value !== 'all' && item.category !== activeCategory.value) return false
    if (!term) return true
    const haystack = [
      item.title,
      item.summary,
      item.why_it_matters,
      item.action,
      ...item.groups,
      ...(item.speakers ?? []),
      ...item.urls,
    ]
      .join(' ')
      .toLocaleLowerCase()
    return haystack.includes(term)
  })
})

function stopPolling(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  if (elapsedTimer !== null) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
}

function startPolling(): void {
  if (pollTimer === null) {
    pollTimer = setInterval(() => {
      void refreshOpsStatus({ fromPoll: true })
    }, 3000)
  }
  if (elapsedTimer === null) {
    nowMs.value = Date.now()
    elapsedTimer = setInterval(() => {
      nowMs.value = Date.now()
    }, 1000)
  }
}

async function loadList(preferredRunId?: string | null): Promise<void> {
  loadingList.value = true
  listError.value = ''
  try {
    const res = await api.digests()
    summaries.value = res.items
    const candidate = preferredRunId ?? selectedRunId.value
    const preferred =
      res.items.find((entry) => entry.run_id === candidate)?.run_id ?? res.items[0]?.run_id ?? null
    if (preferred) {
      await selectRun(preferred, { replaceUrl: true })
    } else {
      selectedRunId.value = null
      detail.value = null
    }
  } catch (err) {
    listError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingList.value = false
  }
}

async function selectRun(runId: string, options?: { replaceUrl?: boolean; skipUrlWrite?: boolean }): Promise<void> {
  const seq = ++detailSeq
  selectedRunId.value = runId
  if (!options?.skipUrlWrite) {
    writeDigestUrl(runId, { replace: Boolean(options?.replaceUrl) })
  }
  loadingDetail.value = true
  detailError.value = ''
  try {
    const data = await api.digestDetail(runId)
    if (seq !== detailSeq) return
    detail.value = data
    activeCategory.value = 'all'
  } catch (err) {
    if (seq !== detailSeq) return
    detail.value = null
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (seq === detailSeq) loadingDetail.value = false
  }
}

async function initOpsAccess(): Promise<void> {
  if (typeof adminApi.authStatus !== 'function') return
  try {
    const auth = await adminApi.authStatus()
    if (!auth) return
    if (auth.authenticated) {
      opsAllowed.value = true
      opsNeedsLogin.value = false
      await refreshOpsStatus()
    } else if (auth.auth_required && !auth.local_only_blocked) {
      opsAllowed.value = false
      opsNeedsLogin.value = true
    }
  } catch {
    // 非管理员环境或单测未 mock adminApi 时静默退化为只读视图
  }
}

async function refreshOpsStatus(options?: { fromPoll?: boolean }): Promise<void> {
  if (!opsAllowed.value || typeof adminApi.digestStatus !== 'function') return
  try {
    const status = await adminApi.digestStatus()
    opsStatus.value = status
    if (typeof status.preferences === 'string' && !prefsDirty.value) {
      savedPreferences.value = status.preferences
      prefsDraft.value = status.preferences
    }
    if (status.job.running) {
      runningSource = 'local'
      externalRunSnapshots = null
      startPolling()
      return
    }
    if (status.job.external_running) {
      if (runningSource !== 'external') {
        externalRunSnapshots = snapshotFormalRuns(status.runs)
      }
      runningSource = 'external'
      startPolling()
      return
    }
    stopPolling()
    if (runningSource === 'local' && options?.fromPoll) {
      runningSource = null
      if (status.job.last_error) {
        opsError.value = `日报任务未完成：${status.job.last_error}`
        opsNotice.value = ''
        showRunsPanel.value = true
      } else {
        opsError.value = ''
        const res = status.job.last_result ?? {}
        const resultStatus = String(res.status ?? '')
        const finishedId = typeof status.job.run_id === 'string' ? status.job.run_id : null
        if (resultStatus === 'already_sent') {
          opsNotice.value = '该日期的正式日报已推送过邮件，已为你定位到对应期数。'
        } else if (resultStatus === 'sent') {
          opsNotice.value = '正式日报已生成并推送至邮箱。'
        } else {
          opsNotice.value = '日报预览已生成，已为你自动刷新列表。'
        }
        await loadList(finishedId)
      }
    } else if (runningSource === 'external' && options?.fromPoll) {
      const before = externalRunSnapshots
      runningSource = null
      externalRunSnapshots = null
      const formalRuns = status.runs.filter((r) => r.kind === 'formal')
      const changed = before
        ? formalRuns.filter((r) => before.get(r.run_id) !== `${r.status}|${r.last_error ?? ''}|${r.sent_at ?? ''}`)
        : []
      const target = changed.length === 1 ? changed[0]! : null
      if (target && (target.last_error || target.status.includes('failed'))) {
        opsError.value = `外部日报任务未完成（${target.day}）：${target.last_error || statusLabel(target.status)}`
        opsNotice.value = ''
        showRunsPanel.value = true
      } else if (target) {
        opsError.value = ''
        opsNotice.value = target.status === 'sent'
          ? `外部日报任务已完成（${target.day} 已推送邮件），已刷新列表。`
          : `外部日报任务已结束（${target.day}），已刷新列表。`
      } else {
        opsError.value = ''
        opsNotice.value = '外部日报任务已结束，请核对下方最新运行记录。'
        if (formalRuns.some((r) => r.can_resume || r.can_send)) {
          showRunsPanel.value = true
        }
      }
      await loadList(target?.has_report ? target.run_id : undefined)
    }
  } catch (err) {
    if (!options?.fromPoll) {
      opsError.value = err instanceof Error ? err.message : String(err)
    } else {
      stopPolling()
    }
  }
}

async function runOpsAction(action: () => Promise<void>, opts?: { allowDuringExternal?: boolean }): Promise<void> {
  const blocked = opts?.allowDuringExternal ? isLocalJobBusy.value : isJobBusy.value
  if (opsBusy.value || blocked) return
  opsBusy.value = true
  opsError.value = ''
  opsNotice.value = ''
  try {
    await action()
  } catch (err) {
    opsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    opsBusy.value = false
  }
}

function triggerPreview(): void {
  void runOpsAction(async () => {
    const dateVal = targetDate.value.trim() || null
    await adminApi.triggerDigestPreview({ date: dateVal })
    runningSource = 'local'
    opsNotice.value = dateVal ? `已启动 ${dateVal} 日报预览生成…` : '已启动近 24 小时日报预览生成…'
    await refreshOpsStatus()
    startPolling()
  }, { allowDuringExternal: true })
}

function triggerFormalRun(): void {
  void runOpsAction(async () => {
    const dayVal = targetDate.value.trim() || null
    await adminApi.triggerDigestRun({ delivery_day: dayVal })
    runningSource = 'local'
    opsNotice.value = dayVal ? `已启动 ${dayVal} 正式日报生成与邮件推送…` : '已启动今日增量正式日报生成与邮件推送…'
    await refreshOpsStatus()
    startPolling()
  })
}

function resumeRun(runId: string): void {
  const isPreview = runId.startsWith('preview-')
  void runOpsAction(async () => {
    await adminApi.resumeDigestRun(runId)
    runningSource = 'local'
    opsNotice.value = isPreview ? `已启动预览断点续跑（${runId}）…` : `已启动断点续跑（${runId}）…`
    await refreshOpsStatus()
    startPolling()
  }, { allowDuringExternal: isPreview })
}

function sendRun(runId: string): void {
  void runOpsAction(async () => {
    await adminApi.sendDigestRun(runId)
    runningSource = 'local'
    opsNotice.value = `已发起补发邮件（${runId}）…`
    await refreshOpsStatus()
    startPolling()
  })
}

function dismissRun(runId: string): void {
  const isPreview = runId.startsWith('preview-')
  void runOpsAction(async () => {
    await adminApi.dismissDigestRun(runId)
    opsNotice.value = `已忽略未完成任务（${runId}）。`
    await refreshOpsStatus()
  }, { allowDuringExternal: isPreview })
}

async function savePreferences(): Promise<void> {
  if (savingPrefs.value) return
  savingPrefs.value = true
  opsError.value = ''
  opsNotice.value = ''
  const next = prefsDraft.value.trim()
  try {
    await adminApi.patchConfig({ digest: { preferences: next } })
    savedPreferences.value = next
    prefsDraft.value = next
    if (opsStatus.value) opsStatus.value.preferences = next
    opsNotice.value = next ? '已保存阅读偏好，后续生成日报时自动生效。' : '已清空自定义偏好，恢复默认通用筛选规则。'
  } catch (err) {
    opsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    savingPrefs.value = false
  }
}

function clearPreferences(): void {
  prefsDraft.value = ''
  void savePreferences()
}

function actionableStripText(run: AdminDigestRunDTO): string {
  const kindLabel = run.kind === 'preview' ? '预览' : '正式日报'
  const progress = run.completed_batches && run.completed_batches > 0
    ? `，已保留 ${run.completed_batches} 批进度`
    : ''
  return `有待处理任务：${run.day} ${kindLabel}（${statusLabel(run.status)}${progress}）`
}

async function toggleSchedulePaused(): Promise<void> {
  if (!opsStatus.value || togglingSchedule.value) return
  togglingSchedule.value = true
  opsError.value = ''
  opsNotice.value = ''
  const nextPaused = !opsStatus.value.schedule_paused
  try {
    await adminApi.patchConfig({ digest: { schedule_paused: nextPaused } })
    opsStatus.value.schedule_paused = nextPaused
    opsNotice.value = nextPaused
      ? '已暂停放行定时日报（定时触发时将自动跳过，仍可随时在此手动触发）。'
      : '已允许定时日报执行（若部署侧定时器已启用，到点将自动运行）。'
  } catch (err) {
    opsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    togglingSchedule.value = false
  }
}

async function refreshAll(): Promise<void> {
  await Promise.all([loadList(), opsAllowed.value ? refreshOpsStatus() : Promise.resolve()])
}

function statusLabel(status: string): string {
  return (
    ({
      sent: '已推送邮件',
      ready: '已生成待发',
      preview: '样稿',
      generating: '生成中断/进行中',
      generation_failed: '生成失败',
      sending: '发送未确认',
      send_not_submitted: '待发送',
      send_failed: '发送失败',
    } as Record<string, string>)[status] ?? status
  )
}

function formatIsoShort(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

function itemSpeakersOf(item: DigestTopicItemDTO): string[] {
  if (item.speakers && item.speakers.length > 0) return item.speakers
  const seen = new Set<string>()
  for (const src of item.sources) {
    const name = src.speaker?.trim()
    if (name && name !== '未知发言人') seen.add(name)
  }
  return [...seen]
}

function askFollowUp(item: DigestTopicItemDTO): void {
  // 单群话题锁定该群；跨群汇总速递卡覆盖多个群时切到全群范围并在提问中点明来源群，避免漏检其他群。
  const sessionId = item.session_ids.length === 1 ? (item.session_ids[0] ?? null) : null
  const groupHint = item.session_ids.length > 1 && item.groups.length > 1
    ? `（涉及群聊：${item.groups.join('、')}）`
    : ''
  const linkHint = item.urls[0] ? `（相关链接：${item.urls[0]}）` : ''
  const prompt = `关于日报里的「${item.title}」${groupHint}${linkHint}，帮我结合群聊原讨论和最新公网资料再深入展开讲讲，顺便说明有没有最新进展或避坑点。`
  emit('ask', { sessionId, prompt })
}

useEventListener(window, 'popstate', () => {
  if (!isDigestUrl()) return
  const fromUrl = readDigestIdFromUrl()
  const target =
    (fromUrl && summaries.value.some((entry) => entry.run_id === fromUrl) ? fromUrl : null) ??
    summaries.value[0]?.run_id ??
    null
  if (target && target !== selectedRunId.value) {
    void selectRun(target, { skipUrlWrite: true })
  }
})

onMounted(() => {
  void loadList()
  void initOpsAccess()
})

onBeforeUnmount(stopPolling)
</script>

<template>
  <div class="digest-shell" data-testid="digest-view">
    <header class="digest-topbar">
      <button type="button" class="digest-back-btn" data-testid="digest-back-btn" @click="emit('exit')">
        ← 返回对话
      </button>
      <div class="digest-brand">
        <h1>每日精选日报</h1>
        <span class="digest-tagline">优先筛选项目链接、实操踩坑与面经，跳过闲聊流水账</span>
      </div>
      <div class="digest-topbar-actions">
        <button
          v-if="opsNeedsLogin"
          type="button"
          class="digest-refresh-btn"
          data-testid="digest-admin-login-btn"
          @click="emit('openAdmin', 'overview')"
        >
          登录后台以生成
        </button>
        <button type="button" class="digest-refresh-btn" :disabled="loadingList" @click="refreshAll">
          {{ loadingList ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </header>

    <!-- 日报操作与任务控制栏（已通过后台鉴权时展示） -->
    <section v-if="opsAllowed && opsStatus" class="digest-ops-bar" data-testid="digest-ops-bar">
      <div class="digest-ops-row">
        <div class="digest-ops-controls">
          <label class="digest-date-field">
            <span>日期</span>
            <input
              v-model="targetDate"
              type="date"
              class="digest-date-input"
              :disabled="opsBusy || isJobBusy"
              aria-label="选择日报日期（留空默认近 24 小时或今日增量）"
              data-testid="digest-date-input"
            />
          </label>
          <button
            type="button"
            class="digest-action-btn primary"
            :disabled="opsBusy || isLocalJobBusy"
            data-testid="digest-trigger-preview"
            @click="triggerPreview"
          >
            {{ isLocalJobBusy && opsStatus.job.action === 'preview' ? '正在生成预览…' : '立即生成预览' }}
          </button>
          <button
            type="button"
            class="digest-action-btn secondary"
            :disabled="opsBusy || isJobBusy || !opsStatus.mail_configured"
            :title="opsStatus.mail_configured ? `将发送至 ${opsStatus.recipient}` : (opsStatus.mail_error || '未配置日报邮件发件（.env.digest）')"
            data-testid="digest-trigger-run"
            @click="triggerFormalRun"
          >
            {{ isLocalJobBusy && opsStatus.job.action === 'run' ? '正在生成并发送…' : '正式生成并发送邮件' }}
          </button>
          <button
            type="button"
            class="digest-action-btn ghost"
            :disabled="togglingSchedule"
            title="仅控制应用层是否放行定时触发；自动运行还需部署侧定时器已启用"
            data-testid="digest-toggle-schedule"
            @click="toggleSchedulePaused"
          >
            {{ opsStatus.schedule_paused ? '定时任务：已暂停拦截（点击放行）' : '定时任务：允许执行（点击暂停）' }}
          </button>
        </div>
        <div class="digest-ops-meta">
          <span class="digest-ops-chip" title="可在管理后台「模型配置」中修改日报模型">
            模型：{{ effectiveModelLabel }}
          </span>
          <button
            type="button"
            class="digest-ops-link"
            data-testid="digest-toggle-prefs"
            @click="showPrefsPanel = !showPrefsPanel"
          >
            {{ showPrefsPanel ? '收起偏好' : '阅读偏好' }}
            <span v-if="hasCustomPrefs" class="digest-pref-badge">已设置</span>
          </button>
          <button
            type="button"
            class="digest-ops-link"
            data-testid="digest-open-groups"
            @click="emit('openAdmin', 'groups')"
          >
            重点关注群
          </button>
          <button
            type="button"
            class="digest-ops-link"
            @click="emit('openAdmin', 'models')"
          >
            切换模型
          </button>
          <button
            type="button"
            class="digest-ops-link"
            data-testid="digest-toggle-runs"
            @click="showRunsPanel = !showRunsPanel"
          >
            {{ showRunsPanel ? '收起任务记录' : `任务记录（${opsStatus.runs.length}）` }}
            <span v-if="actionableRuns.length" class="digest-alert-badge">{{ actionableRuns.length }} 待处理</span>
          </button>
        </div>
      </div>

      <div
        v-if="isJobBusy"
        class="digest-banner info digest-progress-card"
        role="status"
        data-testid="digest-running-banner"
      >
        <div class="digest-progress-head">
          <span class="digest-progress-title">{{ runningBannerText }}</span>
          <span v-if="progressPercent !== null" class="digest-progress-pct" data-testid="digest-progress-pct">
            {{ progressPercent }}%
          </span>
        </div>
        <div
          class="digest-progress-track"
          role="progressbar"
          aria-label="日报生成进度"
          :aria-valuemin="0"
          :aria-valuemax="100"
          :aria-valuenow="progressPercent ?? undefined"
        >
          <div
            class="digest-progress-fill"
            :class="{ 'is-indeterminate': progressPercent === null || progressPercent <= 0 }"
            :style="progressFillStyle"
            data-testid="digest-progress-fill"
          />
        </div>
        <div class="digest-progress-meta">
          <span v-if="progressStageHint">{{ progressStageHint }}</span>
          <span v-if="elapsedText">已用 {{ elapsedText }}</span>
          <span class="digest-progress-poll-hint">每 3 秒自动刷新</span>
        </div>
      </div>
      <div v-if="opsNotice" class="digest-banner success" role="status">{{ opsNotice }}</div>
      <div v-if="opsError" class="digest-banner error" role="alert">{{ opsError }}</div>

      <!-- 轻量待恢复提示条：默认不展开历史报错列表，只安静提示最新 1 条可续跑/待补发任务 -->
      <div
        v-if="latestActionableRun && !showRunsPanel && !isJobBusy"
        class="digest-actionable-strip"
        data-testid="digest-actionable-strip"
      >
        <span class="digest-actionable-text">{{ actionableStripText(latestActionableRun) }}</span>
        <div class="digest-actionable-actions">
          <button
            v-if="latestActionableRun.can_resume"
            type="button"
            class="digest-action-btn primary small"
            :disabled="opsBusy || (latestActionableRun.kind === 'preview' ? isLocalJobBusy : isJobBusy)"
            :data-testid="`digest-strip-resume-${latestActionableRun.run_id}`"
            @click="resumeRun(latestActionableRun.run_id)"
          >
            继续生成
          </button>
          <button
            v-if="latestActionableRun.can_send"
            type="button"
            class="digest-action-btn secondary small"
            :disabled="opsBusy || isJobBusy || !opsStatus.mail_configured"
            :data-testid="`digest-strip-send-${latestActionableRun.run_id}`"
            @click="sendRun(latestActionableRun.run_id)"
          >
            补发邮件
          </button>
          <button
            v-if="latestActionableRun.can_dismiss"
            type="button"
            class="digest-action-btn ghost small"
            :disabled="opsBusy || isLocalJobBusy"
            :data-testid="`digest-strip-dismiss-${latestActionableRun.run_id}`"
            @click="dismissRun(latestActionableRun.run_id)"
          >
            忽略
          </button>
          <button
            v-if="actionableRuns.length > 1"
            type="button"
            class="digest-ops-link"
            @click="showRunsPanel = true"
          >
            查看全部（{{ actionableRuns.length }}）
          </button>
        </div>
      </div>

      <!-- 可编辑阅读偏好面板 -->
      <div v-if="showPrefsPanel" class="digest-prefs-panel" data-testid="digest-prefs-panel">
        <div class="digest-prefs-head">
          <div>
            <strong>自定义阅读偏好</strong>
            <p class="digest-prefs-hint">
              填写你最想看的内容、明确想跳过的话题，以及希望合并成一张清单卡的同类信息（留空则按默认通用标准筛选）。
            </p>
          </div>
          <button
            type="button"
            class="digest-ops-link"
            @click="emit('openAdmin', 'groups')"
          >
            去设置重点关注群 →
          </button>
        </div>
        <textarea
          v-model="prefsDraft"
          rows="4"
          maxlength="4000"
          class="digest-prefs-textarea"
          :disabled="savingPrefs"
          placeholder="例如：重点关注开源工具、实用资源链接与工程实操；跳过游戏排障和纯求职焦虑吐槽；把所有群里的招聘/内推链接与内推码合并成一张速递卡。"
          data-testid="digest-prefs-input"
        />
        <div class="digest-prefs-footer">
          <span class="digest-prefs-count">{{ prefsDraft.length }} / 4000</span>
          <div class="digest-prefs-actions">
            <button
              v-if="hasCustomPrefs || prefsDraft.trim()"
              type="button"
              class="digest-action-btn ghost small"
              :disabled="savingPrefs"
              data-testid="digest-prefs-clear"
              @click="clearPreferences"
            >
              清空恢复默认
            </button>
            <button
              type="button"
              class="digest-action-btn primary small"
              :disabled="savingPrefs || !prefsDirty"
              data-testid="digest-prefs-save"
              @click="savePreferences"
            >
              {{ savingPrefs ? '保存中…' : '保存偏好' }}
            </button>
          </div>
        </div>
      </div>

      <div v-if="showRunsPanel" class="digest-runs-panel" data-testid="digest-runs-panel">
        <div v-if="!opsStatus.runs.length" class="digest-runs-empty">暂无日报运行记录。</div>
        <div v-else class="digest-runs-table">
          <div
            v-for="run in opsStatus.runs"
            :key="run.run_id"
            class="digest-run-record"
            :data-testid="`digest-ops-run-${run.run_id}`"
          >
            <div class="digest-run-record-main">
              <div class="digest-run-record-head">
                <strong>{{ run.day }}</strong>
                <span
                  class="digest-status-pill"
                  :class="{ 'is-sent': run.status === 'sent', 'is-error': run.status.includes('failed') }"
                >
                  {{ statusLabel(run.status) }}
                </span>
                <span v-if="run.kind === 'preview'" class="digest-status-pill">预览</span>
                <span v-if="run.completed_batches && run.completed_batches > 0" class="digest-status-pill is-sent">
                  已保留 {{ run.completed_batches }} 批
                </span>
                <span class="digest-run-record-id">{{ run.run_id }}</span>
                <span class="digest-run-record-time">{{ formatIsoShort(run.created_at) }}</span>
              </div>
              <p v-if="run.last_error" class="digest-run-record-error" :title="run.last_error">{{ run.last_error }}</p>
            </div>
            <div class="digest-run-record-actions">
              <button
                v-if="run.can_resume"
                type="button"
                class="digest-action-btn primary small"
                :disabled="opsBusy || (run.kind === 'preview' ? isLocalJobBusy : isJobBusy)"
                :data-testid="`digest-resume-${run.run_id}`"
                @click="resumeRun(run.run_id)"
              >
                继续生成
              </button>
              <button
                v-if="run.can_send"
                type="button"
                class="digest-action-btn secondary small"
                :disabled="opsBusy || isJobBusy || !opsStatus.mail_configured"
                :data-testid="`digest-send-${run.run_id}`"
                @click="sendRun(run.run_id)"
              >
                补发邮件
              </button>
              <button
                v-if="run.can_dismiss"
                type="button"
                class="digest-action-btn ghost small"
                :disabled="opsBusy || isLocalJobBusy"
                :data-testid="`digest-dismiss-${run.run_id}`"
                @click="dismissRun(run.run_id)"
              >
                忽略
              </button>
              <button
                v-if="run.has_report"
                type="button"
                class="digest-action-btn ghost small"
                @click="selectRun(run.run_id)"
              >
                查看正文
              </button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <div v-if="listError" class="digest-banner error" role="alert">{{ listError }}</div>

    <div v-if="!loadingList && !summaries.length" class="digest-empty-stage" data-testid="digest-empty">
      <h2>还没有已生成的日报</h2>
      <p v-if="opsAllowed">
        直接点击下方按钮即可立即生成一篇群聊精选预览（不发邮件），或触发正式增量日报并推送到邮箱。
      </p>
      <p v-else>
        云端每日精选日报会在设定时间自动整理新增群聊并推送到你的邮箱，登录后也可在网页直接手动生成。
      </p>
      <div class="digest-empty-actions">
        <button
          v-if="opsAllowed"
          type="button"
          class="welcome-start"
          :disabled="opsBusy || isJobBusy"
          @click="triggerPreview"
        >
          {{ isJobBusy ? '正在生成日报…' : '立即生成一期预览' }}
        </button>
        <button type="button" class="digest-action-btn secondary" @click="emit('exit')">返回对话检索群聊</button>
      </div>
    </div>

    <div v-else class="digest-layout">
      <aside class="digest-sidebar" aria-label="历史日报期数">
        <div class="digest-sidebar-head">往期日报（{{ summaries.length }}）</div>
        <div class="digest-run-list" data-testid="digest-run-list">
          <button
            v-for="entry in summaries"
            :key="entry.run_id"
            type="button"
            class="digest-run-item"
            :class="{ active: selectedRunId === entry.run_id }"
            :data-testid="`digest-run-${entry.run_id}`"
            @click="selectRun(entry.run_id)"
          >
            <div class="digest-run-top">
              <strong>{{ entry.day }}</strong>
              <span class="digest-status-pill" :class="entry.status === 'sent' ? 'is-sent' : ''">
                {{ statusLabel(entry.status) }}
              </span>
            </div>
            <div class="digest-run-meta">
              <span>{{ entry.item_count }} 个精选话题</span>
              <span>·</span>
              <span>{{ entry.group_count }} 群</span>
            </div>
            <p v-if="entry.preview_titles.length" class="digest-run-preview">
              {{ entry.preview_titles.join(' / ') }}
            </p>
          </button>
        </div>
      </aside>

      <main class="digest-main">
        <div v-if="loadingDetail" class="digest-loading" role="status">正在加载日报内容…</div>
        <div v-else-if="detailError" class="digest-banner error" role="alert">{{ detailError }}</div>

        <template v-else-if="detail">
          <div class="digest-detail-head">
            <div>
              <div class="digest-meta-row">
                <span class="digest-day-badge">{{ detail.day }}</span>
                <span>读取 {{ detail.root_message_count }} 条消息 · 覆盖 {{ detail.group_count }} 个群</span>
                <span v-if="detail.sent_at">· 邮件已推送</span>
              </div>
              <p v-if="detail.window_start && detail.window_end" class="digest-window-hint">
                时间范围：{{ detail.window_start.replace('T', ' ').replace('+08:00', '') }} 至
                {{ detail.window_end.replace('T', ' ').replace('+08:00', '') }}（北京时间）
              </p>
            </div>
          </div>

          <div class="digest-filter-bar">
            <input
              v-model="searchQuery"
              type="search"
              class="digest-search-input"
              placeholder="在当期日报里搜标题、群名或链接…"
              aria-label="筛选日报话题"
            />
            <div class="digest-category-pills" role="tablist" aria-label="按分类筛选">
              <button
                v-for="cat in categoryOptions"
                :key="cat.id"
                type="button"
                role="tab"
                class="digest-cat-pill"
                :class="{ active: activeCategory === cat.id }"
                :aria-selected="activeCategory === cat.id"
                @click="activeCategory = cat.id"
              >
                {{ cat.label }}
              </button>
            </div>
          </div>

          <p v-if="!filteredItems.length" class="digest-no-match">
            {{ detail.items.length ? '当前筛选条件下没有匹配的话题。' : '本期没有达到精选标准的干货话题（已自动跳过普通闲聊）。' }}
          </p>

          <div v-else class="digest-cards" data-testid="digest-cards">
            <article
              v-for="item in filteredItems"
              :key="item.index"
              class="digest-card"
              :data-testid="`digest-card-${item.index}`"
            >
              <div class="digest-card-meta">
                <span v-if="item.is_priority" class="digest-priority-tag">★ 重点关注</span>
                <span v-if="item.merged" class="digest-merged-tag">汇总速递</span>
                <span class="digest-cat-tag">{{ item.category_label }}</span>
                <span v-for="group in item.groups" :key="group" class="digest-group-tag">{{ group }}</span>
                <span
                  v-for="spk in itemSpeakersOf(item)"
                  :key="spk"
                  class="digest-speaker-tag"
                  title="相关发言群友"
                >
                  @{{ spk }}
                </span>
              </div>

              <h2 class="digest-card-title">{{ item.title }}</h2>

              <div v-if="item.urls.length" class="digest-links-box">
                <div class="digest-links-title">相关资源链接</div>
                <ul>
                  <li v-for="url in item.urls" :key="url">
                    <a :href="url" target="_blank" rel="noopener noreferrer">{{ url }} ↗</a>
                  </li>
                </ul>
              </div>

              <div class="digest-card-body">
                <p v-for="(paraSegs, pIdx) in splitParagraphsWithSpeakers(item.summary, itemSpeakersOf(item))" :key="pIdx">
                  <template v-for="(seg, sIdx) in paraSegs" :key="sIdx">
                    <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </p>
              </div>

              <div v-if="item.why_it_matters || item.action" class="digest-takeaways">
                <p v-if="item.why_it_matters">
                  <strong>能获得什么：</strong>
                  <template v-for="(seg, sIdx) in splitSpeakerMentions(item.why_it_matters, itemSpeakersOf(item))" :key="sIdx">
                    <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </p>
                <p v-if="item.action">
                  <strong>具体用法：</strong>
                  <template v-for="(seg, sIdx) in splitSpeakerMentions(item.action, itemSpeakersOf(item))" :key="sIdx">
                    <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </p>
              </div>

              <details v-if="item.sources.length" class="digest-sources-details">
                <summary>展开原始发言（{{ item.sources.length }} 条引用）</summary>
                <div class="digest-quotes-list">
                  <blockquote v-for="src in item.sources" :key="src.id" class="digest-quote-item">
                    <div class="digest-quote-meta">
                      <span>{{ src.group }}</span>
                      <span>·</span>
                      <span>{{ src.time }}</span>
                      <span>·</span>
                      <span class="digest-quote-speaker" title="群成员">@{{ src.speaker }}</span>
                      <span v-if="src.context_only">（前情）</span>
                    </div>
                    <p>{{ src.quote }}</p>
                  </blockquote>
                </div>
              </details>

              <div class="digest-card-footer">
                <button
                  type="button"
                  class="digest-ask-btn"
                  :data-testid="`digest-ask-${item.index}`"
                  @click="askFollowUp(item)"
                >
                  顺着这条继续问 Trivae →
                </button>
              </div>
            </article>
          </div>
        </template>
      </main>
    </div>
  </div>
</template>
