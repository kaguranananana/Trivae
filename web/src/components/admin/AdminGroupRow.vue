<script setup lang="ts">
import { computed, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminGroupItemDTO, GroupControlRuleDTO, GroupReplyMode, GroupStatsDTO, ModelProfileStatusDTO } from '@/types/admin'

const props = defineProps<{
  item: AdminGroupItemDTO
  stats?: GroupStatsDTO
  profiles: ModelProfileStatusDTO[]
  paused: boolean
  hasAdmins: boolean
  syncing: boolean
}>()
const emit = defineEmits<{ saved: [item: AdminGroupItemDTO]; dirty: [changed: boolean] }>()
const modes: Record<GroupReplyMode, string> = {
  off: '关闭回复', admins_only: '仅管理员', allowlist: '指定成员', everyone: '全体成员',
}
const advanced = ref(false)
const saving = ref(false)
const error = ref('')
const notice = ref('')
const changes = ref<Partial<GroupControlRuleDTO>>({})
const rule = computed(() => ({ ...props.item.rule, ...changes.value }))
const whitelist = ref<string | null>(null)
const dirty = computed(() => Object.keys(changes.value).length > 0)
const latest = computed(() => {
  const ms = props.stats?.latest_timestamp_ms
  return ms ? new Date(ms).toLocaleString('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }) : '—'
})

function change<K extends keyof GroupControlRuleDTO>(key: K, value: GroupControlRuleDTO[K]) {
  error.value = notice.value = ''
  if (JSON.stringify(value) === JSON.stringify(props.item.rule[key])) delete changes.value[key]
  else changes.value[key] = value
  emit('dirty', dirty.value)
}

function updateList(value: string) {
  whitelist.value = value
  change('reply_allowlist_user_ids', value.split(/[\s,，]+/).filter(Boolean))
}

function reset() {
  whitelist.value = null
  changes.value = {}
  error.value = notice.value = ''
  emit('dirty', false)
}

async function save() {
  if (!dirty.value || saving.value || props.syncing) return
  saving.value = true
  error.value = notice.value = ''
  try {
    const { rule: saved } = await adminApi.patchGroup(props.item.group_id, changes.value)
    emit('saved', {
      ...props.item, is_custom_rule: true,
      rule: {
        ...saved, ingest_enabled: saved.ingest_enabled ?? props.item.rule.ingest_enabled,
        digest_enabled: saved.digest_enabled !== false,
        reply_mode: saved.reply_mode ?? props.item.rule.reply_mode,
      },
    })
    reset()
    notice.value = '设置已热更新'
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <form class="admin-group-row" :class="{ 'has-changes': dirty }" :data-testid="`admin-group-row-${item.group_id}`" @submit.prevent="save">
    <fieldset :disabled="saving">
      <div class="admin-group-main">
        <div class="admin-group-info">
          <div class="admin-group-title">
            <strong>{{ item.name === item.group_id ? '群 ' + item.group_id : item.name }}</strong>
            <span v-if="item.name !== item.group_id" class="admin-mono">{{ item.group_id }}</span>
            <span v-if="item.in_qq === false" class="admin-pill">仅本地</span>
            <span v-if="!item.has_session" class="admin-pill">暂无记录</span>
          </div>
          <div class="admin-group-stats">
            <template v-if="stats">
              <span>{{ stats.message_count.toLocaleString('zh-CN') }} 条</span>
              <span>今日 +{{ stats.today_message_count.toLocaleString('zh-CN') }}</span>
              <span>最近 {{ latest }}</span>
            </template>
            <span>今日回复 {{ item.today_reply_count }} 次</span>
          </div>
        </div>
        <div class="admin-group-controls">
          <label class="admin-switch-inline">
            <input
              type="checkbox" role="switch" :checked="rule.ingest_enabled === true"
              :data-testid="`admin-ingest-${item.group_id}`" @change="change('ingest_enabled', ($event.target as HTMLInputElement).checked)"
            />
            实时采集
          </label>
          <label class="admin-switch-inline">
            <input
              type="checkbox" role="switch" :checked="rule.digest_enabled !== false"
              :data-testid="`admin-digest-${item.group_id}`" @change="change('digest_enabled', ($event.target as HTMLInputElement).checked)"
            />
            参与日报
          </label>
          <label class="admin-switch-inline">@ 回复
            <select
              :value="rule.reply_mode" class="admin-compact-select" :data-testid="`admin-group-reply-mode-${item.group_id}`"
              @change="change('reply_mode', ($event.target as HTMLSelectElement).value as GroupReplyMode)"
            >
              <option v-for="(label, mode) in modes" :key="mode" :value="mode">{{ label }}</option>
            </select>
          </label>
          <button type="button" class="admin-btn ghost small" :aria-expanded="advanced" @click="advanced = !advanced">
            {{ advanced ? '收起' : '更多' }}
          </button>
          <button type="submit" class="admin-btn primary small" :disabled="!dirty || syncing" :data-testid="`admin-group-save-${item.group_id}`">
            {{ saving ? '保存中…' : '保存' }}
          </button>
          <button v-if="dirty" class="admin-btn ghost small" type="button" @click="reset">撤销</button>
        </div>
      </div>
      <label v-if="rule.reply_mode === 'allowlist'" class="admin-field">
        <span>允许 @ 提问的 QQ 号，管理员也可以提问</span>
        <input
          :value="whitelist ?? rule.reply_allowlist_user_ids.join(', ')" placeholder="用逗号或空格分隔"
          @input="updateList(($event.target as HTMLInputElement).value)"
        />
      </label>
      <p v-if="paused && rule.reply_mode !== 'off'" class="admin-hint is-danger">全局已暂停回复</p>
      <p v-else-if="rule.reply_mode === 'admins_only' && !hasAdmins" class="admin-hint is-danger">尚未设置管理员，当前无人可触发回复。</p>
      <p v-else-if="rule.reply_mode === 'allowlist' && !hasAdmins && !rule.reply_allowlist_user_ids.length" class="admin-hint is-danger">尚未指定成员或管理员，当前无人可触发回复。</p>
      <p v-else-if="rule.reply_mode !== 'off' && !rule.ingest_enabled" class="admin-hint">采集已关闭，回复只能查询已有记录。</p>
      <div v-if="advanced" class="admin-group-advanced">
        <div class="admin-form-grid">
          <label class="admin-field">本群模型
            <select :value="rule.model_id ?? ''" @change="change('model_id', ($event.target as HTMLSelectElement).value || null)">
              <option value="">使用 QQ 默认模型</option>
              <option v-if="rule.model_id && !profiles.some(p => p.id === rule.model_id)" disabled :value="rule.model_id">原模型不可用</option>
              <option v-for="p in profiles" :key="p.id" :value="p.id">{{ p.id }}</option>
            </select>
          </label>
          <label v-for="field in (['cooldown_seconds', 'daily_limit', 'user_daily_limit'] as const)" :key="field" class="admin-field">
            {{ { cooldown_seconds: '同群冷却（秒）', daily_limit: '群每日上限', user_daily_limit: '单人每日上限' }[field] }}
            <input
              :value="rule[field] ?? ''" type="number" :min="field === 'cooldown_seconds' ? 0 : 1"
              :max="field === 'cooldown_seconds' ? 3600 : undefined" :step="field === 'cooldown_seconds' ? 'any' : 1"
              placeholder="使用全局设置" @input="change(field, ($event.target as HTMLInputElement).value === '' ? null : ($event.target as HTMLInputElement).valueAsNumber)"
            />
          </label>
        </div>
        <p v-if="stats" class="admin-hint">已索引 {{ stats.semantic_chunk_count.toLocaleString('zh-CN') }} 个向量块</p>
      </div>
      <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
      <div v-else-if="notice" class="admin-hint is-accent" role="status">{{ notice }}</div>
    </fieldset>
  </form>
</template>
