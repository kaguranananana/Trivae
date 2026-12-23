<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { adminApi } from '@/api/admin'
import type {
  AdminGroupItemDTO,
  EffectiveModelDTO,
  GroupControlRuleDTO,
  GroupReplyMode,
  GroupStatsDTO,
  ModelProfileStatusDTO,
  OneBotControlConfigDTO,
} from '@/types/admin'

type DetailFieldKey = 'reply_mode' | 'reply_allowlist_user_ids' | 'model_id' | 'cooldown_seconds' | 'daily_limit' | 'user_daily_limit'
type QuickFieldKey = 'ingest_enabled' | 'digest_enabled' | 'digest_priority' | 'reply_mode'

const props = defineProps<{
  item: AdminGroupItemDTO
  stats?: GroupStatsDTO
  profiles: ModelProfileStatusDTO[]
  effectiveOnebotModel?: EffectiveModelDTO | null
  globalPolicy: OneBotControlConfigDTO
  paused: boolean
  hasAdmins: boolean
  syncing: boolean
}>()

const emit = defineEmits<{
  saved: [item: AdminGroupItemDTO]
  dirty: [changed: boolean]
  busy: [saving: boolean]
}>()

const modes: Record<GroupReplyMode, string> = {
  off: '关闭回复',
  admins_only: '仅管理员',
  allowlist: '指定成员',
  everyone: '全体成员',
}

const expanded = ref(false)
const quickSaving = ref(false)
const detailSaving = ref(false)
const quickErrors = ref<Partial<Record<QuickFieldKey, string>>>({})
const detailError = ref('')
const statusText = ref('')
const detailNotice = ref('')
const optimisticQuick = ref<Partial<Pick<AdminGroupItemDTO['rule'], QuickFieldKey>>>({})
const detailChanges = ref<Partial<Pick<AdminGroupItemDTO['rule'], DetailFieldKey>>>({})
const whitelistInput = ref<string | null>(null)
const allowlistEl = ref<HTMLInputElement | null>(null)

let pendingQuickPatch: Partial<Pick<AdminGroupItemDTO['rule'], QuickFieldKey>> = {}
let writeChain: Promise<void> = Promise.resolve()
let quickQueued = false
let latestCommittedRule: AdminGroupItemDTO['rule'] | null = null
let statusTimer: ReturnType<typeof setTimeout> | null = null

watch(
  () => props.item.rule,
  next => {
    if (!quickSaving.value && !detailSaving.value) latestCommittedRule = next
  },
)

const rule = computed(() => ({
  ...props.item.rule,
  ...optimisticQuick.value,
  ...detailChanges.value,
}))

const detailDirty = computed(() => Object.keys(detailChanges.value).length > 0)
const quickErrorText = computed(() => Object.values(quickErrors.value).filter(Boolean).join('；'))
const isDormantGroup = computed(() => !rule.value.ingest_enabled && rule.value.reply_mode === 'off' && !props.item.has_session)
const digestState = computed<'active' | 'import_only' | 'standby' | 'excluded'>(() => {
  if (!rule.value.digest_enabled) return 'excluded'
  if (rule.value.ingest_enabled) return 'active'
  return props.item.has_session ? 'import_only' : 'standby'
})

const digestCaption = computed(() => ({
  active: '生效中',
  import_only: '仅导入',
  standby: '待机',
  excluded: '已排除',
}[digestState.value]))

const isPriorityDigest = computed(() => rule.value.digest_priority === 'priority')

const digestTooltip = computed(() => ({
  active: '实时采集的新消息将纳入日报',
  import_only: '未开实时采集，仅在新导入消息时纳入日报',
  standby: '默认允许纳入日报；开启实时采集或导入消息后自动生效',
  excluded: '已显式排除，不纳入日报',
}[digestState.value]))

const hasCustomDetail = computed(() =>
  props.item.rule.model_id !== null
  || props.item.rule.cooldown_seconds !== null
  || props.item.rule.daily_limit !== null
  || props.item.rule.user_daily_limit !== null
  || props.item.rule.reply_allowlist_user_ids.length > 0,
)

const replyWarning = computed<{ text: string; danger: boolean } | null>(() => {
  if (rule.value.reply_mode === 'off') return null
  if (props.paused) return { text: '全局已暂停', danger: true }
  if (rule.value.reply_mode === 'admins_only' && !props.hasAdmins) return { text: '未设管理员', danger: true }
  if (rule.value.reply_mode === 'allowlist' && !props.hasAdmins && !rule.value.reply_allowlist_user_ids.length) {
    return { text: '待填白名单', danger: true }
  }
  if (!rule.value.ingest_enabled) return { text: '仅查历史', danger: false }
  return null
})

const inheritedModelLabel = computed(() => {
  const eff = props.effectiveOnebotModel
  const modelName = eff?.profile_id || eff?.model
  return modelName ? `继承 QQ 默认（${modelName}）` : '继承 QQ 默认模型'
})

const detailPlaceholders = computed(() => ({
  cooldown_seconds: `继承全局（${props.globalPolicy.default_group_cooldown_seconds} 秒）`,
  daily_limit: props.globalPolicy.default_group_daily_limit !== null
    ? `继承全局（${props.globalPolicy.default_group_daily_limit} 次）`
    : '继承全局（不限制）',
  user_daily_limit: props.globalPolicy.default_user_daily_limit !== null
    ? `继承全局（${props.globalPolicy.default_user_daily_limit} 次）`
    : '继承全局（不限制）',
}))

const latest = computed(() => {
  const ms = props.stats?.latest_timestamp_ms
  return ms
    ? new Date(ms).toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      })
    : '—'
})

function setBusy() {
  emit('busy', quickSaving.value || detailSaving.value)
}

function flashStatus(text: string) {
  if (statusTimer) clearTimeout(statusTimer)
  statusText.value = text
  statusTimer = setTimeout(() => {
    statusText.value = ''
    statusTimer = null
  }, 2400)
}

function mergeSavedRule(saved: GroupControlRuleDTO, fallback: AdminGroupItemDTO['rule']): AdminGroupItemDTO {
  const mergedRule: AdminGroupItemDTO['rule'] = {
    ...saved,
    ingest_enabled: saved.ingest_enabled ?? fallback.ingest_enabled,
    digest_enabled: saved.digest_enabled !== false,
    digest_priority: saved.digest_priority ?? fallback.digest_priority ?? 'normal',
    reply_mode: saved.reply_mode ?? fallback.reply_mode,
  }
  latestCommittedRule = mergedRule
  return {
    ...props.item,
    is_custom_rule: true,
    rule: mergedRule,
  }
}

function enqueueSerializedWrite(task: () => Promise<void>): Promise<void> {
  const next = writeChain.then(task, task)
  writeChain = next.catch(() => {})
  return next
}

function scheduleQuickFlush() {
  if (quickQueued) return
  quickQueued = true
  void enqueueSerializedWrite(async () => {
    quickQueued = false
    quickSaving.value = true
    setBusy()
    try {
      while (Object.keys(pendingQuickPatch).length > 0) {
        const batch = pendingQuickPatch
        pendingQuickPatch = {}
        const keys = Object.keys(batch) as QuickFieldKey[]
        const baseRule = latestCommittedRule ?? props.item.rule
        try {
          const { rule: saved } = await adminApi.patchGroup(props.item.group_id, batch)
          const nextOptimistic = { ...optimisticQuick.value }
          const nextErrors = { ...quickErrors.value }
          for (const key of keys) {
            if (!(key in pendingQuickPatch) && nextOptimistic[key] === batch[key]) {
              delete nextOptimistic[key]
            }
            delete nextErrors[key]
          }
          optimisticQuick.value = nextOptimistic
          quickErrors.value = nextErrors
          emit('saved', mergeSavedRule(saved, { ...baseRule, ...batch }))
          if (Object.keys(nextErrors).length === 0) flashStatus('已热更新')
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err)
          const nextOptimistic = { ...optimisticQuick.value }
          const nextErrors = { ...quickErrors.value }
          for (const key of keys) {
            if (!(key in pendingQuickPatch) && nextOptimistic[key] === batch[key]) {
              delete nextOptimistic[key]
            }
            nextErrors[key] = message
          }
          optimisticQuick.value = nextOptimistic
          quickErrors.value = nextErrors
        }
      }
    } finally {
      quickSaving.value = false
      setBusy()
    }
  })
}

function applyQuickChange<K extends QuickFieldKey>(key: K, value: AdminGroupItemDTO['rule'][K]) {
  if (props.syncing) return
  if (key === 'reply_mode') {
    if (detailSaving.value) return
    const mode = value as GroupReplyMode
    const committedMode = (latestCommittedRule ?? props.item.rule).reply_mode
    // 进入「指定成员」须经详情面板与白名单一同显式保存，避免立即激活历史旧名单。
    if (mode === 'allowlist' && committedMode !== 'allowlist') {
      const nextErrors = { ...quickErrors.value }
      delete nextErrors.reply_mode
      quickErrors.value = nextErrors
      changeDetail('reply_mode', 'allowlist')
      expanded.value = true
      void nextTick(() => allowlistEl.value?.focus())
      return
    }
    if ('reply_mode' in detailChanges.value || (mode !== 'allowlist' && 'reply_allowlist_user_ids' in detailChanges.value)) {
      const nextDetail = { ...detailChanges.value }
      delete nextDetail.reply_mode
      if (mode !== 'allowlist') {
        delete nextDetail.reply_allowlist_user_ids
        whitelistInput.value = null
      }
      detailChanges.value = nextDetail
      emit('dirty', Object.keys(nextDetail).length > 0)
    }
    if (mode === committedMode && !('reply_mode' in optimisticQuick.value) && !('reply_mode' in pendingQuickPatch)) {
      return
    }
  }
  const nextErrors = { ...quickErrors.value }
  delete nextErrors[key]
  quickErrors.value = nextErrors
  optimisticQuick.value = { ...optimisticQuick.value, [key]: value }
  pendingQuickPatch = { ...pendingQuickPatch, [key]: value }
  scheduleQuickFlush()
}

function changeDetail<K extends DetailFieldKey>(key: K, value: AdminGroupItemDTO['rule'][K]) {
  detailError.value = detailNotice.value = ''
  const committed = latestCommittedRule ?? props.item.rule
  const next = { ...detailChanges.value }
  if (JSON.stringify(value) === JSON.stringify(committed[key])) delete next[key]
  else next[key] = value
  detailChanges.value = next
  emit('dirty', Object.keys(next).length > 0)
}

function updateWhitelist(value: string) {
  whitelistInput.value = value
  changeDetail('reply_allowlist_user_ids', value.split(/[\s,，]+/).filter(Boolean))
}

function resetDetail() {
  whitelistInput.value = null
  detailChanges.value = {}
  detailError.value = detailNotice.value = ''
  emit('dirty', false)
}

async function saveDetail() {
  if (!detailDirty.value || detailSaving.value || props.syncing) return
  detailSaving.value = true
  detailError.value = detailNotice.value = ''
  setBusy()
  const patch = { ...detailChanges.value }
  try {
    await enqueueSerializedWrite(async () => {
      const baseRule = latestCommittedRule ?? props.item.rule
      const { rule: saved } = await adminApi.patchGroup(props.item.group_id, patch)
      emit('saved', mergeSavedRule(saved, { ...baseRule, ...patch }))
    })
    resetDetail()
    detailNotice.value = '详情设置已热更新'
  } catch (err) {
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    detailSaving.value = false
    setBusy()
  }
}

onBeforeUnmount(() => {
  if (statusTimer) clearTimeout(statusTimer)
})
</script>

<template>
  <div
    class="admin-group-row"
    :class="{ 'is-expanded': expanded, 'is-dormant-row': isDormantGroup && !expanded, 'has-changes': detailDirty }"
    :data-testid="`admin-group-row-${item.group_id}`"
  >
    <div class="admin-group-main">
      <div class="admin-group-info">
        <div class="admin-group-title">
          <strong :title="item.name === item.group_id ? '群 ' + item.group_id : item.name">
            {{ item.name === item.group_id ? '群 ' + item.group_id : item.name }}
          </strong>
          <span v-if="item.in_qq === false" class="admin-pill">仅本地</span>
          <span v-else-if="!item.has_session" class="admin-pill">暂无记录</span>
        </div>
        <div class="admin-group-meta">
          <span class="admin-mono">{{ item.group_id }}</span>
          <span v-if="stats" class="admin-num">今日 +{{ stats.today_message_count.toLocaleString('zh-CN') }}</span>
          <span class="admin-num">已用 {{ item.today_reply_count }}</span>
          <span
            v-if="replyWarning"
            class="admin-group-inline-tag"
            :class="replyWarning.danger ? 'is-danger' : 'is-warn'"
          >
            {{ replyWarning.text }}
          </span>
          <span v-if="statusText" class="admin-group-inline-tag is-accent" role="status">{{ statusText }}</span>
        </div>
      </div>

      <div class="admin-group-cell admin-group-switch-cell">
        <span class="admin-group-mobile-label">实时采集</span>
        <label class="admin-group-switch-wrap">
          <input
            type="checkbox"
            role="switch"
            :checked="rule.ingest_enabled === true"
            :disabled="syncing"
            :aria-label="`群 ${item.name} 实时采集`"
            :data-testid="`admin-ingest-${item.group_id}`"
            @change="applyQuickChange('ingest_enabled', ($event.target as HTMLInputElement).checked)"
          />
          <span class="admin-switch-state" :class="rule.ingest_enabled ? 'is-accent' : 'is-muted'">
            {{ rule.ingest_enabled ? '开启' : '关闭' }}
          </span>
        </label>
      </div>

      <div class="admin-group-cell admin-group-switch-cell">
        <span class="admin-group-mobile-label">参与日报</span>
        <label class="admin-group-switch-wrap" :title="digestTooltip">
          <input
            type="checkbox"
            role="switch"
            :class="{ 'is-dormant': digestState === 'standby' }"
            :checked="rule.digest_enabled !== false"
            :disabled="syncing"
            :aria-label="`群 ${item.name} 参与日报（${digestCaption}）`"
            :data-testid="`admin-digest-${item.group_id}`"
            @change="applyQuickChange('digest_enabled', ($event.target as HTMLInputElement).checked)"
          />
          <span
            class="admin-switch-state"
            :class="digestState === 'active' || digestState === 'import_only' ? 'is-accent' : 'is-muted'"
          >
            {{ digestCaption }}
          </span>
        </label>
      </div>

      <div class="admin-group-cell admin-group-priority-cell">
        <span class="admin-group-mobile-label">重点关注</span>
        <button
          type="button"
          class="admin-priority-toggle"
          :class="{ 'is-priority': isPriorityDigest }"
          :disabled="syncing || rule.digest_enabled === false"
          :aria-pressed="isPriorityDigest"
          :aria-label="`群 ${item.name} 日报档位（${isPriorityDigest ? '重点关注' : '普通'}）`"
          :title="rule.digest_enabled === false ? '请先开启「参与日报」' : (isPriorityDigest ? '重点关注群：日报置顶展示并精读保留细节（点击改为普通）' : '普通群：日报从严筛选（点击设为重点关注群）')"
          :data-testid="`admin-digest-priority-${item.group_id}`"
          @click="applyQuickChange('digest_priority', isPriorityDigest ? 'normal' : 'priority')"
        >
          {{ isPriorityDigest ? '★ 重点' : '☆ 普通' }}
        </button>
      </div>

      <div class="admin-group-cell admin-group-reply-cell">
        <span class="admin-group-mobile-label">@ 回复</span>
        <select
          :value="rule.reply_mode"
          class="admin-compact-select"
          :disabled="syncing || detailSaving"
          :aria-label="`群 ${item.name} @ 回复权限`"
          :data-testid="`admin-group-reply-mode-${item.group_id}`"
          @change="applyQuickChange('reply_mode', ($event.target as HTMLSelectElement).value as GroupReplyMode)"
        >
          <option v-for="(label, mode) in modes" :key="mode" :value="mode">{{ label }}</option>
        </select>
      </div>

      <div class="admin-group-cell admin-group-action-cell">
        <button
          type="button"
          class="admin-btn ghost small admin-group-settings-btn"
          :class="{ 'has-dot': detailDirty || hasCustomDetail, 'is-dirty-dot': detailDirty }"
          :aria-expanded="expanded"
          :data-testid="`admin-group-settings-${item.group_id}`"
          @click="expanded = !expanded"
        >
          {{ expanded ? '收起' : '设置' }}
        </button>
      </div>
    </div>

    <div v-if="quickErrorText" class="admin-banner error admin-group-quick-error" role="alert">
      {{ quickErrorText }}
    </div>

    <form v-if="expanded" class="admin-group-advanced" @submit.prevent="saveDetail">
      <fieldset class="admin-form" :disabled="detailSaving || syncing">
        <div v-if="rule.reply_mode === 'allowlist'" class="admin-group-detail-block">
          <label class="admin-field">
            <span>允许 @ 提问的 QQ 号（管理员始终可提问，点击「保存设置」后生效）</span>
            <input
              ref="allowlistEl"
              :value="whitelistInput ?? rule.reply_allowlist_user_ids.join(', ')"
              placeholder="用逗号或空格分隔"
              :data-testid="`admin-group-allowlist-${item.group_id}`"
              @input="updateWhitelist(($event.target as HTMLInputElement).value)"
            />
          </label>
        </div>

        <div class="admin-form-grid">
          <label class="admin-field">
            回复模型
            <select
              :value="rule.model_id ?? ''"
              :data-testid="`admin-group-model-${item.group_id}`"
              @change="changeDetail('model_id', ($event.target as HTMLSelectElement).value || null)"
            >
              <option value="">{{ inheritedModelLabel }}</option>
              <option v-if="rule.model_id && !profiles.some(p => p.id === rule.model_id)" disabled :value="rule.model_id">
                原模型不可用（{{ rule.model_id }}）
              </option>
              <option v-for="p in profiles" :key="p.id" :value="p.id">{{ p.id }}</option>
            </select>
          </label>
          <label
            v-for="field in (['cooldown_seconds', 'daily_limit', 'user_daily_limit'] as const)"
            :key="field"
            class="admin-field"
          >
            {{ { cooldown_seconds: '同群冷却（秒）', daily_limit: '本群每日上限', user_daily_limit: '单人每日上限' }[field] }}
            <input
              :value="rule[field] ?? ''"
              type="number"
              :min="field === 'cooldown_seconds' ? 0 : 1"
              :max="field === 'cooldown_seconds' ? 3600 : undefined"
              :step="field === 'cooldown_seconds' ? 'any' : 1"
              :placeholder="detailPlaceholders[field]"
              @input="changeDetail(
                field,
                ($event.target as HTMLInputElement).value === ''
                  ? null
                  : ($event.target as HTMLInputElement).valueAsNumber,
              )"
            />
            <small v-if="field === 'user_daily_limit'">按 QQ 号跨群及私聊累计</small>
          </label>
        </div>

        <div class="admin-group-metrics-bar">
          <span>历史消息 <strong>{{ stats ? stats.message_count.toLocaleString('zh-CN') : '—' }}</strong></span>
          <span>今日入库 <strong>{{ stats ? `+${stats.today_message_count.toLocaleString('zh-CN')}` : '—' }}</strong></span>
          <span>今日已用 <strong>{{ item.today_reply_count }} 次</strong></span>
          <span>最近消息 <strong>{{ latest }}</strong></span>
          <span>向量块 <strong>{{ stats ? stats.semantic_chunk_count.toLocaleString('zh-CN') : '—' }}</strong></span>
        </div>

        <div v-if="detailError" class="admin-banner error" role="alert">{{ detailError }}</div>

        <div class="admin-actions-row">
          <button
            type="submit"
            class="admin-btn primary small admin-fixed-save-btn"
            :disabled="!detailDirty || detailSaving || syncing"
            :data-testid="`admin-group-save-${item.group_id}`"
          >
            {{ detailSaving ? '保存中…' : '保存设置' }}
          </button>
          <button
            type="button"
            class="admin-btn ghost small"
            :disabled="!detailDirty || detailSaving"
            @click="resetDetail"
          >
            撤销
          </button>
          <span v-if="detailNotice" class="admin-hint is-accent" role="status">{{ detailNotice }}</span>
        </div>
      </fieldset>
    </form>
  </div>
</template>
