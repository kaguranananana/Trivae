import { computed, ref } from 'vue'
import { useIntervalFn } from '@vueuse/core'
import { adminApi } from '@/api/admin'
import { errorMessage } from '@/api/http'
import type { AdminDigestRunDTO, AdminDigestStatusDTO } from '@/types/admin'
import { digestStatusLabel } from '@/utils/format'

function snapshotFormalRuns(runs: AdminDigestRunDTO[]): Map<string, string> {
  const map = new Map<string, string>()
  for (const r of runs) {
    if (r.kind === 'formal') map.set(r.run_id, `${r.status}|${r.last_error ?? ''}|${r.sent_at ?? ''}`)
  }
  return map
}

export function useDigestOps(onReloadList: (preferredRunId?: string | null) => Promise<void>) {
  const opsAllowed = ref(false)
  const opsNeedsLogin = ref(false)
  const opsStatus = ref<AdminDigestStatusDTO | null>(null)
  const opsBusy = ref(false)
  const opsNotice = ref('')
  const opsError = ref('')
  const targetDate = ref('')
  const showRunsPanel = ref(false)
  const prefsDraft = ref('')
  const savedPreferences = ref('')
  const savingPrefs = ref(false)
  const togglingSchedule = ref(false)
  const nowMs = ref(Date.now())

  let runningSource: 'local' | 'external' | null = null
  let externalRunSnapshots: Map<string, string> | null = null

  const isLocalJobBusy = computed(() => Boolean(opsStatus.value?.job.running))
  const isJobBusy = computed(() => Boolean(opsStatus.value?.job.running || opsStatus.value?.job.external_running))
  const prefsDirty = computed(() => prefsDraft.value.trim() !== savedPreferences.value.trim())

  const { pause: pausePoll, resume: resumePoll } = useIntervalFn(
    () => {
      void refreshOpsStatus({ fromPoll: true })
    },
    3000,
    { immediate: false },
  )

  const { pause: pauseClock, resume: resumeClock } = useIntervalFn(
    () => {
      nowMs.value = Date.now()
    },
    1000,
    { immediate: false },
  )

  function stopPolling(): void {
    pausePoll()
    pauseClock()
  }

  function startPolling(): void {
    nowMs.value = Date.now()
    resumePoll()
    resumeClock()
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
        if (runningSource !== 'external') externalRunSnapshots = snapshotFormalRuns(status.runs)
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
          const resultStatus = String(status.job.last_result?.status ?? '')
          const finishedId = typeof status.job.run_id === 'string' ? status.job.run_id : null
          opsNotice.value =
            resultStatus === 'already_sent'
              ? '该日期的正式日报已推送过邮件，已为你定位到对应期数。'
              : resultStatus === 'sent'
                ? '正式日报已生成并推送至邮箱。'
                : '日报预览已生成，已为你自动刷新列表。'
          await onReloadList(finishedId)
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
          opsError.value = `外部日报任务未完成（${target.day}）：${target.last_error || digestStatusLabel(target.status)}`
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
          if (formalRuns.some((r) => r.can_resume || r.can_send)) showRunsPanel.value = true
        }
        await onReloadList(target?.has_report ? target.run_id : undefined)
      }
    } catch (err) {
      if (!options?.fromPoll) opsError.value = errorMessage(err)
      else stopPolling()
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
      opsError.value = errorMessage(err)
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
      opsError.value = errorMessage(err)
    } finally {
      savingPrefs.value = false
    }
  }

  function clearPreferences(): void {
    prefsDraft.value = ''
    void savePreferences()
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
      opsError.value = errorMessage(err)
    } finally {
      togglingSchedule.value = false
    }
  }

  return {
    opsAllowed,
    opsNeedsLogin,
    opsStatus,
    opsBusy,
    opsNotice,
    opsError,
    targetDate,
    showRunsPanel,
    prefsDraft,
    savedPreferences,
    savingPrefs,
    togglingSchedule,
    nowMs,
    isLocalJobBusy,
    isJobBusy,
    initOpsAccess,
    refreshOpsStatus,
    triggerPreview,
    triggerFormalRun,
    resumeRun,
    sendRun,
    dismissRun,
    savePreferences,
    clearPreferences,
    toggleSchedulePaused,
  }
}
