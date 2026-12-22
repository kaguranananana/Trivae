<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminGroupItemDTO, AdminGroupsResponseDTO, GroupStatsDTO, ModelProfileStatusDTO } from '@/types/admin'
import AdminGroupRow from './AdminGroupRow.vue'

const directory = ref<AdminGroupsResponseDTO | null>(null)
const profiles = ref<ModelProfileStatusDTO[]>([])
const stats = ref<Record<string, GroupStatsDTO>>({})
const syncing = ref(false)
const localError = ref('')
const syncError = ref('')
const statsError = ref('')
const modelsError = ref('')
const statsPending = ref(false)
const savingGlobal = ref(false)
const error = ref('')
const notice = ref('')
const query = ref('')
const filter = ref<'all' | 'joined' | 'on' | 'off' | 'digest' | 'reply'>('all')
const dirty = ref(new Set<string>())
const policy = ref({
  reply_paused: false, adminIds: '', private_reply_enabled: false, privateIds: '', customIds: false,
  cooldown: 0 as number | '', groupLimit: '' as number | '', userLimit: '' as number | '',
})
const globalDirty = ref(false)
const groups = computed(() => directory.value?.groups ?? [])
const joined = computed(() => groups.value.filter(g => g.in_qq))
const filters = computed(() => [
  { id: 'all', label: '全部', count: groups.value.length },
  { id: 'joined', label: 'QQ 已加入', count: joined.value.length },
  { id: 'on', label: '已开采集', count: groups.value.filter(g => g.rule.ingest_enabled).length },
  { id: 'off', label: '未开采集', count: groups.value.filter(g => !g.rule.ingest_enabled).length },
  { id: 'digest', label: '参与日报', count: groups.value.filter(g => g.rule.digest_enabled).length },
  { id: 'reply', label: '已设回复', count: groups.value.filter(g => g.rule.reply_mode !== 'off').length },
] as const)
const visible = computed(() => {
  const text = query.value.trim().toLowerCase()
  return new Set(groups.value.filter(g => {
    if (!g.name.toLowerCase().includes(text) && !g.group_id.includes(text)) return false
    switch (filter.value) {
      case 'joined': return g.in_qq
      case 'on': return g.rule.ingest_enabled
      case 'off': return !g.rule.ingest_enabled
      case 'digest': return g.rule.digest_enabled
      case 'reply': return g.rule.reply_mode !== 'off'
      default: return true
    }
  }).map(g => g.group_id))
})
const canAdd = computed(() => /^[1-9][0-9]*$/.test(query.value.trim()) && !groups.value.some(g => g.group_id === query.value.trim()))

function showGroup(gid: string) {
  query.value = gid
  filter.value = 'all'
}

function addDraft() {
  if (!directory.value || !canAdd.value) return
  const gid = query.value.trim()
  const defaults = directory.value.startup_defaults
  directory.value.groups.unshift({
    group_id: gid, name: gid, session_id: 'qq:' + gid, platform: 'qq', chat_type: 'group',
    in_qq: null, has_session: false, today_reply_count: 0, is_custom_rule: false,
    rule: {
      ingest_enabled: defaults.ingest_group_ids === null || defaults.ingest_group_ids.includes(gid),
      digest_enabled: true,
      reply_mode: defaults.reply_group_ids.includes(gid) ? 'everyone' : 'off',
      model_id: null, reply_allowlist_user_ids: [], cooldown_seconds: null, daily_limit: null, user_daily_limit: null,
    },
  })
  showGroup(gid)
}

function hydratePolicy(data: AdminGroupsResponseDTO) {
  const ob = data.onebot
  policy.value = {
    reply_paused: ob.reply_paused,
    adminIds: ob.admin_user_ids.join(', '),
    private_reply_enabled: ob.private_reply_enabled,
    privateIds: (ob.private_reply_user_ids ?? data.startup_defaults.private_reply_user_ids).join(', '),
    customIds: ob.private_reply_user_ids !== null,
    cooldown: ob.default_group_cooldown_seconds,
    groupLimit: ob.default_group_daily_limit ?? '',
    userLimit: ob.default_user_daily_limit ?? '',
  }
}

function apply(data: AdminGroupsResponseDTO) {
  directory.value = data
  if (!globalDirty.value) hydratePolicy(data)
}

function refresh() {
  if (syncing.value || dirty.value.size || globalDirty.value) return
  syncing.value = true
  localError.value = syncError.value = modelsError.value = ''
  let receivedQQ = false
  const local = adminApi.groups().then(data => { if (!receivedQQ) apply(data) })
    .catch(err => { localError.value = String(err) })
  const live = adminApi.qqGroups().then(data => {
    if ('error' in data) {
      syncError.value = data.error.message
      return
    }
    receivedQQ = true
    apply(data)
  }).catch(err => { syncError.value = String(err) })
  void Promise.all([local, live]).finally(() => {
    syncing.value = false
    if (syncError.value && filter.value === 'joined') filter.value = 'all'
  })
  void adminApi.getConfig().then(data => { profiles.value = data.model_profiles.filter(p => p.ready) })
    .catch(err => { modelsError.value = String(err) })
  if (!statsPending.value) {
    statsPending.value = true
    statsError.value = ''
    void adminApi.groupStats().then(data => { stats.value = data })
      .catch(err => { statsError.value = String(err) })
      .finally(() => { statsPending.value = false })
  }
}

function saved(item: AdminGroupItemDTO) {
  const index = groups.value.findIndex(g => g.group_id === item.group_id)
  if (index >= 0) groups.value[index] = item
}

function parseIds(text: string) {
  return text.split(/[\s,，]+/).filter(Boolean)
}

async function savePolicy() {
  if (!directory.value || savingGlobal.value || syncing.value) return
  const draft = policy.value
  savingGlobal.value = true
  error.value = notice.value = ''
  try {
    const candidate = {
      reply_paused: draft.reply_paused, admin_user_ids: parseIds(draft.adminIds),
      private_reply_enabled: draft.private_reply_enabled,
      private_reply_user_ids: draft.customIds ? parseIds(draft.privateIds) : null,
      default_group_cooldown_seconds: draft.cooldown,
      default_group_daily_limit: draft.groupLimit === '' ? null : draft.groupLimit,
      default_user_daily_limit: draft.userLimit === '' ? null : draft.userLimit,
    }
    const current = directory.value.onebot
    const patch = Object.fromEntries(Object.entries(candidate).filter(([key, value]) =>
      JSON.stringify(value) !== JSON.stringify(current[key as keyof typeof candidate])))
    const result = await adminApi.patchConfig({ onebot: patch })
    directory.value.onebot = result.config.onebot
    hydratePolicy(directory.value)
    globalDirty.value = false
    notice.value = '全局权限已保存'
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    savingGlobal.value = false
  }
}

onMounted(refresh)
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-groups">
    <div class="admin-section-head">
      <div>
        <h2>群聊与权限</h2>
        <p class="admin-subtitle">实时采集控制新消息入库。群成员 @ 机器人提问时，只能查询本群记录。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="syncing || !!dirty.size || globalDirty" @click="refresh">
        {{ syncing ? '同步中…' : '同步 QQ 群' }}
      </button>
    </div>
    <div v-if="!directory && localError" class="admin-banner error" role="alert">{{ localError }}</div>
    <div v-if="!directory && syncError" class="admin-hint" role="status">{{ syncError }}</div>
    <p v-if="!directory && syncing" class="admin-muted">正在读取本地群聊…</p>
    <template v-if="directory">
      <details class="admin-card admin-policy">
        <summary>
          <strong>全局权限、私聊与限额</strong>
          <span class="admin-pill" :class="directory.onebot.reply_paused ? 'danger' : 'accent'">
            {{ directory.onebot.reply_paused ? '已暂停所有回复' : '未暂停回复' }}
          </span>
          <span v-if="globalDirty" class="admin-hint">未保存</span>
        </summary>
        <form @submit.prevent="savePolicy" @input="globalDirty = true; notice = ''">
          <fieldset class="admin-form" :disabled="savingGlobal || syncing">
            <label class="admin-switch-inline">
              <input v-model="policy.reply_paused" type="checkbox" data-testid="admin-global-pause-checkbox" />
              暂停群聊和私聊回复，继续采集
            </label>
            <div class="admin-form-grid">
              <label class="admin-field">管理员 QQ 号
                <input v-model="policy.adminIds" placeholder="用逗号或空格分隔" data-testid="admin-qq-admins-input" />
              </label>
              <label class="admin-field">同群冷却（秒）<input v-model="policy.cooldown" type="number" min="0" max="3600" step="any" required /></label>
              <label class="admin-field">单群每日回复上限<input v-model="policy.groupLimit" type="number" min="1" placeholder="不限制" /></label>
              <label class="admin-field">单人每日回复上限<input v-model="policy.userLimit" type="number" min="1" placeholder="不限制" /></label>
            </div>
            <label class="admin-switch-inline"><input v-model="policy.private_reply_enabled" type="checkbox" />允许指定成员私聊查询全部群聊</label>
            <label class="admin-switch-inline"><input v-model="policy.customIds" type="checkbox" />自定义私聊名单</label>
            <label class="admin-field">允许私聊的 QQ 号
              <input v-model="policy.privateIds" :disabled="!policy.customIds" placeholder="空名单不允许任何人私聊" />
            </label>
            <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
            <div class="admin-actions-row">
              <button type="submit" class="admin-btn primary" :disabled="syncing" data-testid="admin-save-global-onebot">保存全局权限</button>
              <button v-if="globalDirty" type="button" class="admin-btn ghost" @click="hydratePolicy(directory); globalDirty = false">撤销</button>
              <span class="admin-hint is-accent" role="status">{{ notice }}</span>
            </div>
          </fieldset>
        </form>
      </details>

      <article class="admin-card">
        <div class="admin-card-head admin-card-head-wrap">
          <div>
            <h3>{{ syncing ? '正在同步 QQ 群…' : syncError ? '本地群聊与已配置群' : '当前 QQ 已加入 ' + joined.length + ' 个群' }}</h3>
            <p v-if="syncError" class="admin-hint" role="status">{{ syncError }}。当前只显示本地记录和规则。</p>
            <p v-if="directory.startup_defaults.ingest_group_ids === null" class="admin-hint">旧接收端正在默认采集所有群，请同步升级。</p>
            <p v-else-if="!directory.startup_defaults.ingest_group_ids.length" class="admin-hint">默认不采集。打开目标群的实时采集并保存后生效。</p>
            <p v-if="statsPending" class="admin-hint">正在统计消息，不影响设置权限。</p>
            <p v-if="statsError || modelsError" class="admin-hint is-danger">{{ statsError ? '消息统计加载失败' : '模型列表加载失败' }}</p>
          </div>
          <input v-model="query" type="search" class="admin-search-input" aria-label="搜索群名或群号" placeholder="搜索群名或群号" />
        </div>
        <div class="admin-actions-row">
          <button
            v-for="f in filters" :key="f.id" type="button" class="admin-btn small"
            :class="filter === f.id ? 'primary' : 'ghost'" :aria-pressed="filter === f.id"
            :disabled="f.id === 'joined' && (!!syncError || syncing)" @click="filter = f.id"
          >
            {{ f.label }} {{ f.id === 'joined' && (syncError || syncing) ? '—' : f.count }}
          </button>
        </div>
        <div v-if="dirty.size" class="admin-hint">有 {{ dirty.size }} 个群尚未保存，请逐群保存或撤销后再同步。</div>
        <div class="admin-group-list">
          <AdminGroupRow
            v-for="item in groups" v-show="visible.has(item.group_id)" :key="item.group_id"
            :item="item" :stats="stats[item.session_id]" :profiles="profiles" :paused="directory.onebot.reply_paused"
            :syncing="syncing" :has-admins="!!directory.onebot.admin_user_ids.length"
            @saved="saved" @dirty="$event ? dirty.add(item.group_id) : dirty.delete(item.group_id)"
          />
        </div>
        <div v-if="!visible.size && !syncing" class="admin-muted">没有匹配的群聊。可以搜索完整群号来手动设置。</div>
        <div v-if="canAdd && !syncing" class="admin-actions-row">
          <button type="button" class="admin-btn secondary" @click="addDraft">手动设置群 {{ query.trim() }}</button>
          <span class="admin-hint">保存后生效，不会自动加入该群。</span>
        </div>
      </article>
    </template>
  </section>
</template>
