<script setup lang="ts">
import { computed, ref } from 'vue'
import { digestStatusLabel, formatEffectiveModel, formatMonthDayTime } from '@/utils/format'
import type { AdminDigestRunDTO, AdminDigestStatusDTO } from '@/types/admin'

const props = defineProps<{
  opsStatus: AdminDigestStatusDTO
  opsBusy: boolean
  opsNotice: string
  opsError: string
  isLocalJobBusy: boolean
  isJobBusy: boolean
  nowMs: number
  targetDate: string
  showRunsPanel: boolean
  prefsDraft: string
  savedPreferences: string
  savingPrefs: boolean
  togglingSchedule: boolean
}>()

const emit = defineEmits<{
  'update:targetDate': [value: string]
  'update:showRunsPanel': [value: boolean]
  'update:prefsDraft': [value: string]
  preview: []
  run: []
  resume: [runId: string]
  send: [runId: string]
  dismiss: [runId: string]
  'select-run': [runId: string]
  'save-prefs': []
  'clear-prefs': []
  'toggle-schedule': []
  openAdmin: [tab: 'overview' | 'models' | 'groups']
}>()

const showPrefsPanel = ref(false)

const actionableRuns = computed<AdminDigestRunDTO[]>(() =>
  props.opsStatus.runs.filter((r) => r.can_resume || r.can_send),
)
const latestActionableRun = computed<AdminDigestRunDTO | null>(() => actionableRuns.value[0] ?? null)
const hasCustomPrefs = computed(() => props.savedPreferences.trim().length > 0)
const prefsDirty = computed(() => props.prefsDraft.trim() !== props.savedPreferences.trim())

const effectiveModelLabel = computed(() =>
  formatEffectiveModel(props.opsStatus.effective_model, {
    unconfiguredText: '未配置可用模型',
    readyFallback: '已就绪',
  }),
)

const jobProgress = computed(() =>
  props.opsStatus.job.running ? (props.opsStatus.job.progress ?? null) : null,
)

const progressPercent = computed<number | null>(() => {
  const p = jobProgress.value
  if (!p || !Number.isFinite(p.total) || p.total <= 0) return null
  return Math.round((Math.max(0, Math.min(p.completed, p.total)) / p.total) * 100)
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
    if (p.phase === 'synthesis') parts.push(`全部分批（${p.batch_count} 批）已读完，正在综合成稿`)
    else if (p.phase === 'finalizing') parts.push(`共 ${p.batch_count} 批，正在排版落盘`)
    else if (p.phase === 'sending') parts.push('正文已生成，正在推送邮件')
    else parts.push(`批次 ${Math.min(p.batch_index || 0, p.batch_count)} / ${p.batch_count}`)
  }
  if (p.reused_batches && p.reused_batches > 0) parts.push(`已复用 ${p.reused_batches} 批`)
  return parts.join(' · ')
})

const elapsedText = computed(() => {
  const started = props.opsStatus.job.started_at_ms
  if (!props.opsStatus.job.running || !started) return ''
  const totalSec = Math.max(0, Math.floor((props.nowMs - started) / 1000))
  const mins = Math.floor(totalSec / 60)
  const secs = totalSec % 60
  return mins > 0 ? `${mins} 分 ${secs} 秒` : `${secs} 秒`
})

const runningBannerText = computed(() => {
  const job = props.opsStatus.job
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

function actionableStripText(run: AdminDigestRunDTO): string {
  const kindLabel = run.kind === 'preview' ? '预览' : '正式日报'
  const progress = run.completed_batches && run.completed_batches > 0
    ? `，已保留 ${run.completed_batches} 批进度`
    : ''
  return `有待处理任务：${run.day} ${kindLabel}（${digestStatusLabel(run.status)}${progress}）`
}

interface RunActionButton {
  key: 'resume' | 'send' | 'dismiss'
  label: string
  variant: 'primary' | 'secondary' | 'ghost'
  disabled: boolean
  testId: string
  onClick: () => void
}

function getRunActions(run: AdminDigestRunDTO, prefix: 'digest' | 'digest-strip'): RunActionButton[] {
  const actions: RunActionButton[] = []
  if (run.can_resume) {
    actions.push({
      key: 'resume',
      label: '继续生成',
      variant: 'primary',
      disabled: props.opsBusy || (run.kind === 'preview' ? props.isLocalJobBusy : props.isJobBusy),
      testId: `${prefix}-resume-${run.run_id}`,
      onClick: () => emit('resume', run.run_id),
    })
  }
  if (run.can_send) {
    actions.push({
      key: 'send',
      label: '补发邮件',
      variant: 'secondary',
      disabled: props.opsBusy || props.isJobBusy || !props.opsStatus.mail_configured,
      testId: `${prefix}-send-${run.run_id}`,
      onClick: () => emit('send', run.run_id),
    })
  }
  if (run.can_dismiss) {
    actions.push({
      key: 'dismiss',
      label: '忽略',
      variant: 'ghost',
      disabled: props.opsBusy || props.isLocalJobBusy,
      testId: `${prefix}-dismiss-${run.run_id}`,
      onClick: () => emit('dismiss', run.run_id),
    })
  }
  return actions
}
</script>

<template>
  <section class="digest-ops-bar" data-testid="digest-ops-bar">
    <div class="digest-ops-row">
      <div class="digest-ops-controls">
        <label class="digest-date-field">
          <span>日期</span>
          <input
            :value="targetDate"
            type="date"
            class="digest-date-input"
            :disabled="opsBusy || isJobBusy"
            aria-label="选择日报日期（留空默认近 24 小时或今日增量）"
            data-testid="digest-date-input"
            @input="emit('update:targetDate', ($event.target as HTMLInputElement).value)"
          />
        </label>
        <button
          type="button"
          class="digest-action-btn primary"
          :disabled="opsBusy || isLocalJobBusy"
          data-testid="digest-trigger-preview"
          @click="emit('preview')"
        >
          {{ isLocalJobBusy && opsStatus.job.action === 'preview' ? '正在生成预览…' : '立即生成预览' }}
        </button>
        <button
          type="button"
          class="digest-action-btn secondary"
          :disabled="opsBusy || isJobBusy || !opsStatus.mail_configured"
          :title="opsStatus.mail_configured ? `将发送至 ${opsStatus.recipient}` : (opsStatus.mail_error || '未配置日报邮件发件（.env.digest）')"
          data-testid="digest-trigger-run"
          @click="emit('run')"
        >
          {{ isLocalJobBusy && opsStatus.job.action === 'run' ? '正在生成并发送…' : '正式生成并发送邮件' }}
        </button>
        <button
          type="button"
          class="digest-action-btn ghost"
          :disabled="togglingSchedule"
          title="仅控制应用层是否放行定时触发；自动运行还需部署侧定时器已启用"
          data-testid="digest-toggle-schedule"
          @click="emit('toggle-schedule')"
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
        <button type="button" class="digest-ops-link" data-testid="digest-open-groups" @click="emit('openAdmin', 'groups')">
          重点关注群
        </button>
        <button type="button" class="digest-ops-link" @click="emit('openAdmin', 'models')">
          切换模型
        </button>
        <button
          type="button"
          class="digest-ops-link"
          data-testid="digest-toggle-runs"
          @click="emit('update:showRunsPanel', !showRunsPanel)"
        >
          {{ showRunsPanel ? '收起任务记录' : `任务记录（${opsStatus.runs.length}）` }}
          <span v-if="actionableRuns.length" class="digest-alert-badge">{{ actionableRuns.length }} 待处理</span>
        </button>
      </div>
    </div>

    <div v-if="isJobBusy" class="digest-banner info digest-progress-card" role="status" data-testid="digest-running-banner">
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

    <div
      v-if="latestActionableRun && !showRunsPanel && !isJobBusy"
      class="digest-actionable-strip"
      data-testid="digest-actionable-strip"
    >
      <span class="digest-actionable-text">{{ actionableStripText(latestActionableRun) }}</span>
      <div class="digest-actionable-actions">
        <button
          v-for="btn in getRunActions(latestActionableRun, 'digest-strip')"
          :key="btn.key"
          type="button"
          class="digest-action-btn small"
          :class="btn.variant"
          :disabled="btn.disabled"
          :data-testid="btn.testId"
          @click="btn.onClick"
        >
          {{ btn.label }}
        </button>
        <button v-if="actionableRuns.length > 1" type="button" class="digest-ops-link" @click="emit('update:showRunsPanel', true)">
          查看全部（{{ actionableRuns.length }}）
        </button>
      </div>
    </div>

    <div v-if="showPrefsPanel" class="digest-prefs-panel" data-testid="digest-prefs-panel">
      <div class="digest-prefs-head">
        <div>
          <strong>自定义阅读偏好</strong>
          <p class="digest-prefs-hint">
            填写你最想看的内容、明确想跳过的话题，以及希望合并成一张清单卡的同类信息（留空则按默认通用标准筛选）。
          </p>
        </div>
        <button type="button" class="digest-ops-link" @click="emit('openAdmin', 'groups')">去设置重点关注群 →</button>
      </div>
      <textarea
        :value="prefsDraft"
        rows="4"
        maxlength="4000"
        class="digest-prefs-textarea"
        :disabled="savingPrefs"
        placeholder="例如：重点关注开源工具、实用资源链接与工程实操；跳过游戏排障和纯求职焦虑吐槽；把所有群里的招聘/内推链接与内推码合并成一张速递卡。"
        data-testid="digest-prefs-input"
        @input="emit('update:prefsDraft', ($event.target as HTMLTextAreaElement).value)"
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
            @click="emit('clear-prefs')"
          >
            清空恢复默认
          </button>
          <button
            type="button"
            class="digest-action-btn primary small"
            :disabled="savingPrefs || !prefsDirty"
            data-testid="digest-prefs-save"
            @click="emit('save-prefs')"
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
                {{ digestStatusLabel(run.status) }}
              </span>
              <span v-if="run.kind === 'preview'" class="digest-status-pill">预览</span>
              <span v-if="run.completed_batches && run.completed_batches > 0" class="digest-status-pill is-sent">
                已保留 {{ run.completed_batches }} 批
              </span>
              <span class="digest-run-record-id">{{ run.run_id }}</span>
              <span class="digest-run-record-time">{{ formatMonthDayTime(run.created_at) }}</span>
            </div>
            <p v-if="run.last_error" class="digest-run-record-error" :title="run.last_error">{{ run.last_error }}</p>
          </div>
          <div class="digest-run-record-actions">
            <button
              v-for="btn in getRunActions(run, 'digest')"
              :key="btn.key"
              type="button"
              class="digest-action-btn small"
              :class="btn.variant"
              :disabled="btn.disabled"
              :data-testid="btn.testId"
              @click="btn.onClick"
            >
              {{ btn.label }}
            </button>
            <button v-if="run.has_report" type="button" class="digest-action-btn ghost small" @click="emit('select-run', run.run_id)">
              查看正文
            </button>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
