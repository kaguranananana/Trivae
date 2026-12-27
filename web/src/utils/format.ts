const DIGEST_STATUS_FULL: Record<string, string> = {
  sent: '已推送邮件',
  ready: '已生成待发',
  preview: '样稿',
  generating: '生成中断/进行中',
  generation_failed: '生成失败',
  sending: '发送未确认',
  send_not_submitted: '待发送',
  send_failed: '发送失败',
}

const DIGEST_STATUS_COMPACT: Record<string, string> = {
  ...DIGEST_STATUS_FULL,
  sent: '已发邮件',
  generating: '生成中断',
}

export function formatMonthDayTime(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '' || value === 0) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

export function formatMonthDayTimeSeconds(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '' || value === 0) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

export function formatClockSeconds(ms: number): string {
  return new Date(ms).toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

export function formatDateTimeSecond(ms: number | null | undefined, emptyFallback = '未知'): string {
  if (ms === null || ms === undefined || ms === 0) return emptyFallback
  return new Date(ms).toLocaleString('zh-CN', { hour12: false })
}

export function digestStatusLabel(status: string, variant: 'full' | 'compact' = 'full'): string {
  const table = variant === 'compact' ? DIGEST_STATUS_COMPACT : DIGEST_STATUS_FULL
  return table[status] ?? status
}

export interface EffectiveModelLike {
  status?: string
  profile_id?: string | null
  model?: string | null
  reasoning_effort?: string | null
  error?: string | null
}

export function formatEffectiveModel(
  eff: EffectiveModelLike | null | undefined,
  options?: {
    includeEffort?: boolean
    includeError?: boolean
    unconfiguredText?: string
    readyFallback?: string
  },
): string {
  const unconfigured = options?.unconfiguredText ?? '未配置'
  if (!eff || eff.status !== 'ready') {
    if (options?.includeError && eff?.error) return `不可用（${eff.error}）`
    return unconfigured
  }
  const baseName = eff.profile_id && eff.model && eff.profile_id !== eff.model
    ? `${eff.profile_id} (${eff.model})`
    : (eff.model || eff.profile_id || options?.readyFallback || unconfigured)
  if (options?.includeEffort && eff.reasoning_effort) {
    return `${baseName} · ${eff.reasoning_effort}`
  }
  return baseName
}

export function parseIdList(text: string): string[] {
  return text.split(/[\s,，]+/).filter(Boolean)
}
