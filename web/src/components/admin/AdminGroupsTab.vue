<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type {
  AdminGroupItemDTO,
  AdminGroupsResponseDTO,
  EffectiveModelDTO,
  GroupStatsDTO,
  ModelProfileStatusDTO,
} from '@/types/admin'
import AdminGroupRow from './AdminGroupRow.vue'

type GroupFilterId = 'all' | 'on' | 'digest' | 'reply' | 'inactive'

const directory = ref<AdminGroupsResponseDTO | null>(null)
const profiles = ref<ModelProfileStatusDTO[]>([])
const effectiveOnebotModel = ref<EffectiveModelDTO | null>(null)
const stats = ref<Record<string, GroupStatsDTO>>({})
const orderedIds = ref<string[]>([])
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
const filter = ref<GroupFilterId>('all')
const dirty = ref(new Set<string>())
const savingGroups = ref(new Set<string>())
const policy = ref({
  reply_paused: false,
  adminIds: '',
  private_reply_enabled: false,
  privateIds: '',
  customIds: false,
  cooldown: 0 as number | '',
  groupLimit: '' as number | '',
  userLimit: '' as number | '',
})
const globalDirty = ref(false)

const groups = computed(() => directory.value?.groups ?? [])
const joined = computed(() => groups.value.filter(g => g.in_qq))

function isEffectiveDigest(group: AdminGroupItemDTO): boolean {
  return group.rule.digest_enabled && (group.rule.ingest_enabled || group.has_session)
}

function groupSortTier(group: AdminGroupItemDTO): number {
  if (group.rule.ingest_enabled || group.rule.reply_mode !== 'off') return 0
  if (group.has_session || group.is_custom_rule) return 1
  return 2
}

function buildOrderedIds(items: AdminGroupItemDTO[]): string[] {
  return [...items]
    .sort((a, b) => {
      const tierDiff = groupSortTier(a) - groupSortTier(b)
      if (tierDiff !== 0) return tierDiff
      const localDiff = Number(a.in_qq === false) - Number(b.in_qq === false)
      if (localDiff !== 0) return localDiff
      const nameDiff = a.name.localeCompare(b.name, 'zh-CN')
      if (nameDiff !== 0) return nameDiff
      return a.group_id.localeCompare(b.group_id)
    })
    .map(g => g.group_id)
}

const orderedGroups = computed(() => {
  const byId = new Map(groups.value.map(g => [g.group_id, g]))
  const result: AdminGroupItemDTO[] = []
  const seen = new Set<string>()
  for (const gid of orderedIds.value) {
    const item = byId.get(gid)
    if (item) {
      result.push(item)
      seen.add(gid)
    }
  }
  for (const item of groups.value) {
    if (!seen.has(item.group_id)) result.push(item)
  }
  return result
})

const filters = computed(() => [
  { id: 'all' as const, label: '全部', count: groups.value.length, title: '全部已知群聊' },
  { id: 'on' as const, label: '已开采集', count: groups.value.filter(g => g.rule.ingest_enabled).length, title: '已开启实时采集的群聊' },
  { id: 'digest' as const, label: '有效日报', count: groups.value.filter(isEffectiveDigest).length, title: '已开采集或有本地记录且未排除日报的群聊' },
  { id: 'reply' as const, label: '已设回复', count: groups.value.filter(g => g.rule.reply_mode !== 'off').length, title: '已开启 @ 机器人回复的群聊' },
  { id: 'inactive' as const, label: '未启用', count: groups.value.filter(g => !g.rule.ingest_enabled && g.rule.reply_mode === 'off').length, title: '未开启实时采集且关闭回复的群聊' },
])

const visible = computed(() => {
  const text = query.value.trim().toLowerCase()
  return new Set(
    orderedGroups.value
      .filter(g => {
        if (text && !g.name.toLowerCase().includes(text) && !g.group_id.includes(text)) return false
        switch (filter.value) {
          case 'on': return g.rule.ingest_enabled
          case 'digest': return isEffectiveDigest(g)
          case 'reply': return g.rule.reply_mode !== 'off'
          case 'inactive': return !g.rule.ingest_enabled && g.rule.reply_mode === 'off'
          default: return true
        }
      })
      .map(g => g.group_id),
  )
})

const canAdd = computed(() =>
  /^[1-9][0-9]*$/.test(query.value.trim()) && !groups.value.some(g => g.group_id === query.value.trim()),
)

const globalSummary = computed(() => {
  if (!directory.value) return ''
  const ob = directory.value.onebot
  const parts = [
    `管理员 ${ob.admin_user_ids.length} 人`,
    ob.private_reply_enabled ? '私聊已开' : '私聊关闭',
    `默认冷却 ${ob.default_group_cooldown_seconds}s`,
  ]
  if (ob.default_group_daily_limit !== null) parts.push(`群限 ${ob.default_group_daily_limit}/日`)
  if (ob.default_user_daily_limit !== null) parts.push(`人限 ${ob.default_user_daily_limit}/日`)
  return parts.join(' · ')
})

const directoryHeading = computed(() => {
  if (syncing.value) return '正在同步 QQ 群…'
  if (syncError.value) return `本地群聊与已配置群（${groups.value.length}）`
  return `当前 QQ 已加入 ${joined.value.length} 个群`
})

const directoryStatusNote = computed(() => {
  if (syncError.value) return { text: `${syncError.value}，当前仅显示本地记录与已配置规则。`, tone: 'muted' as const }
  if (directory.value?.startup_defaults.ingest_group_ids === null) {
    return { text: '旧接收端正在默认采集所有群，请同步升级。', tone: 'muted' as const }
  }
  if (statsError.value) return { text: '消息统计加载失败，不影响设置权限。', tone: 'danger' as const }
  if (modelsError.value) return { text: '模型列表加载失败，暂不可修改群专属模型。', tone: 'danger' as const }
  return null
})

function setGroupFlag(target: Set<string>, groupId: string, active: boolean) {
  const next = new Set(target)
  if (active) next.add(groupId)
  else next.delete(groupId)
  return next
}

function showGroup(gid: string) {
  query.value = gid
  filter.value = 'all'
}

function addDraft() {
  if (!directory.value || !canAdd.value) return
  const gid = query.value.trim()
  const defaults = directory.value.startup_defaults
  directory.value.groups.unshift({
    group_id: gid,
    name: gid,
    session_id: 'qq:' + gid,
    platform: 'qq',
    chat_type: 'group',
    in_qq: null,
    has_session: false,
    today_reply_count: 0,
    is_custom_rule: false,
    rule: {
      ingest_enabled: defaults.ingest_group_ids === null || defaults.ingest_group_ids.includes(gid),
      digest_enabled: true,
      digest_priority: 'normal',
      reply_mode: defaults.reply_group_ids.includes(gid) ? 'everyone' : 'off',
      model_id: null,
      reply_allowlist_user_ids: [],
      cooldown_seconds: null,
      daily_limit: null,
      user_daily_limit: null,
    },
  })
  orderedIds.value = [gid, ...orderedIds.value.filter(id => id !== gid)]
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
  orderedIds.value = buildOrderedIds(data.groups)
  if (!globalDirty.value) hydratePolicy(data)
}

function refresh() {
  if (syncing.value || dirty.value.size || savingGroups.value.size || globalDirty.value) return
  syncing.value = true
  localError.value = syncError.value = modelsError.value = ''
  let receivedQQ = false
  const local = adminApi.groups()
    .then(data => { if (!receivedQQ) apply(data) })
    .catch(err => { localError.value = String(err) })
  const live = adminApi.qqGroups()
    .then(data => {
      if ('error' in data) {
        syncError.value = data.error.message
        return
      }
      receivedQQ = true
      apply(data)
    })
    .catch(err => { syncError.value = String(err) })
  void Promise.all([local, live]).finally(() => {
    syncing.value = false
  })
  void adminApi.getConfig()
    .then(data => {
      profiles.value = data.model_profiles.filter(p => p.ready)
      effectiveOnebotModel.value = data.effective_models.onebot
    })
    .catch(err => { modelsError.value = String(err) })
  if (!statsPending.value) {
    statsPending.value = true
    statsError.value = ''
    void adminApi.groupStats()
      .then(data => { stats.value = data })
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
      reply_paused: draft.reply_paused,
      admin_user_ids: parseIds(draft.adminIds),
      private_reply_enabled: draft.private_reply_enabled,
      private_reply_user_ids: draft.customIds ? parseIds(draft.privateIds) : null,
      default_group_cooldown_seconds: draft.cooldown,
      default_group_daily_limit: draft.groupLimit === '' ? null : draft.groupLimit,
      default_user_daily_limit: draft.userLimit === '' ? null : draft.userLimit,
    }
    const current = directory.value.onebot
    const patch = Object.fromEntries(
      Object.entries(candidate).filter(([key, value]) =>
        JSON.stringify(value) !== JSON.stringify(current[key as keyof typeof candidate]),
      ),
    )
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
        <p class="admin-subtitle">采集控制新消息入库；日报汇总未排除的群，设为重点关注的群置顶精读、普通群从严筛选；@ 回复仅查本群记录。</p>
      </div>
      <button
        type="button"
        class="admin-btn secondary"
        :disabled="syncing || !!dirty.size || !!savingGroups.size || globalDirty"
        @click="refresh"
      >
        {{ syncing ? '同步中…' : '同步 QQ 群' }}
      </button>
    </div>

    <div v-if="!directory && localError" class="admin-banner error" role="alert">{{ localError }}</div>
    <div v-if="!directory && syncError" class="admin-hint" role="status">{{ syncError }}</div>
    <p v-if="!directory && syncing" class="admin-muted">正在读取本地群聊…</p>

    <template v-if="directory">
      <details class="admin-card admin-policy">
        <summary class="admin-policy-summary">
          <div class="admin-policy-status">
            <span class="admin-policy-dot" :class="directory.onebot.reply_paused ? 'danger' : 'accent'" />
            <strong>{{ directory.onebot.reply_paused ? '已暂停所有回复' : '全局回复正常' }}</strong>
            <span class="admin-policy-meta">{{ globalSummary }}</span>
            <span v-if="globalDirty" class="admin-pill">未保存</span>
          </div>
          <span class="admin-policy-toggle">全局策略设置</span>
        </summary>

        <form @submit.prevent="savePolicy" @input="globalDirty = true; notice = ''">
          <fieldset class="admin-form" :disabled="savingGlobal || syncing">
            <div class="admin-policy-group">
              <div class="admin-policy-group-title">回复总控与管理员</div>
              <label class="admin-switch-inline">
                <input v-model="policy.reply_paused" type="checkbox" data-testid="admin-global-pause-checkbox" />
                暂停所有群聊与私聊回复（不影响实时采集）
              </label>
              <label class="admin-field">
                管理员 QQ 号
                <input v-model="policy.adminIds" placeholder="用逗号或空格分隔" data-testid="admin-qq-admins-input" />
              </label>
            </div>

            <div class="admin-policy-group">
              <div class="admin-policy-group-title">默认回复限额</div>
              <div class="admin-form-grid admin-form-grid-3">
                <label class="admin-field">
                  同群冷却（秒）
                  <input v-model="policy.cooldown" type="number" min="0" max="3600" step="any" required />
                </label>
                <label class="admin-field">
                  单群每日上限
                  <input v-model="policy.groupLimit" type="number" min="1" placeholder="不限制" />
                </label>
                <label class="admin-field">
                  单人每日上限
                  <input v-model="policy.userLimit" type="number" min="1" placeholder="不限制" />
                  <small>按 QQ 号跨群及私聊累计</small>
                </label>
              </div>
            </div>

            <div class="admin-policy-group">
              <div class="admin-policy-group-title">私聊查询权限</div>
              <div class="admin-actions-row">
                <label class="admin-switch-inline">
                  <input v-model="policy.private_reply_enabled" type="checkbox" />
                  允许指定成员私聊查询全部群聊
                </label>
                <label class="admin-switch-inline">
                  <input v-model="policy.customIds" type="checkbox" />
                  自定义私聊名单
                </label>
              </div>
              <label class="admin-field">
                允许私聊的 QQ 号
                <input v-model="policy.privateIds" :disabled="!policy.customIds" placeholder="空名单不允许任何人私聊" />
              </label>
            </div>

            <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
            <div class="admin-actions-row">
              <button type="submit" class="admin-btn primary" :disabled="syncing" data-testid="admin-save-global-onebot">
                保存全局权限
              </button>
              <button
                type="button"
                class="admin-btn ghost"
                :disabled="!globalDirty || savingGlobal"
                @click="hydratePolicy(directory); globalDirty = false"
              >
                撤销
              </button>
              <span class="admin-hint is-accent" role="status">{{ notice }}</span>
            </div>
          </fieldset>
        </form>
      </details>

      <article class="admin-card admin-groups-card">
        <div class="admin-card-head admin-card-head-wrap">
          <div class="admin-groups-heading">
            <h3>{{ directoryHeading }}</h3>
            <p v-if="directoryStatusNote" class="admin-hint" :class="{ 'is-danger': directoryStatusNote.tone === 'danger' }" role="status">
              {{ directoryStatusNote.text }}
            </p>
          </div>
          <input
            v-model="query"
            type="search"
            class="admin-search-input"
            aria-label="搜索群名或群号"
            placeholder="搜索群名或群号"
          />
        </div>

        <div class="admin-groups-toolbar">
          <div class="admin-groups-filters" role="group" aria-label="群聊筛选">
            <button
              v-for="f in filters"
              :key="f.id"
              type="button"
              class="admin-btn small"
              :class="filter === f.id ? 'primary' : 'ghost'"
              :aria-pressed="filter === f.id"
              :title="f.title"
              @click="filter = f.id"
            >
              <span>{{ f.label }}</span>
              <span class="admin-filter-count">{{ f.count }}</span>
            </button>
          </div>
          <span class="admin-groups-toolbar-status" role="status">
            <template v-if="dirty.size">{{ dirty.size }} 个群详情未保存</template>
            <template v-else-if="statsPending">消息统计加载中…</template>
          </span>
        </div>

        <div v-show="visible.size" class="admin-group-table">
          <div class="admin-group-header" aria-hidden="true">
            <span>群聊</span>
            <span class="is-center">实时采集</span>
            <span class="is-center">参与日报</span>
            <span class="is-center">重点关注</span>
            <span>@ 回复</span>
            <span class="is-center">操作</span>
          </div>
          <AdminGroupRow
            v-for="item in orderedGroups"
            v-show="visible.has(item.group_id)"
            :key="item.group_id"
            :item="item"
            :stats="stats[item.session_id]"
            :profiles="profiles"
            :effective-onebot-model="effectiveOnebotModel"
            :global-policy="directory.onebot"
            :paused="directory.onebot.reply_paused"
            :syncing="syncing"
            :has-admins="!!directory.onebot.admin_user_ids.length"
            @saved="saved"
            @dirty="dirty = setGroupFlag(dirty, item.group_id, $event)"
            @busy="savingGroups = setGroupFlag(savingGroups, item.group_id, $event)"
          />
        </div>

        <div v-if="!visible.size && !syncing" class="admin-empty-box admin-muted">
          没有匹配的群聊。可以输入完整 QQ 群号来手动添加规则。
        </div>
        <div v-if="canAdd && !syncing" class="admin-actions-row">
          <button type="button" class="admin-btn secondary" @click="addDraft">手动设置群 {{ query.trim() }}</button>
          <span class="admin-hint">添加后即可配置规则，不会自动加入该群。</span>
        </div>
      </article>
    </template>
  </section>
</template>
