<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type {
  AdminConfigResponseDTO,
  AdminGroupItemDTO,
  AdminGroupsResponseDTO,
  GroupReplyMode,
} from '@/types/admin'

const configData = ref<AdminConfigResponseDTO | null>(null)
const groupsData = ref<AdminGroupsResponseDTO | null>(null)
const loading = ref(false)
const savingGlobal = ref(false)
const savingGroupId = ref<string | null>(null)
const error = ref('')
const notice = ref('')

// 全局 OneBot 设置表单
const replyPaused = ref(false)
const adminUserIdsText = ref('')
const privateReplyEnabled = ref(true)
const privateReplyUserIdsText = ref('')
const useCustomPrivateIds = ref(false)
const defaultCooldown = ref<string | number>('15')
const defaultGroupDailyLimit = ref<string | number>('')
const defaultUserDailyLimit = ref<string | number>('')

// 群搜索与新增
const searchQuery = ref('')
const newGroupId = ref('')
const expandedGroupId = ref<string | null>(null)

interface GroupDraft {
  ingest_enabled: boolean
  initial_ingest_enabled: boolean
  reply_mode: GroupReplyMode
  allowlistText: string
  cooldownText: string | number
  dailyLimitText: string | number
  userDailyLimitText: string | number
  modelId: string
}

function parseOptionalNumber(raw: string | number | null | undefined): number | null {
  const text = String(raw ?? '').trim()
  if (!text) return null
  const num = Number(text)
  return Number.isFinite(num) ? num : null
}

const drafts = ref<Record<string, GroupDraft>>({})

const replyModeLabels: Record<GroupReplyMode, string> = {
  off: '关闭回复',
  admins_only: '仅管理员（自己）',
  allowlist: '指定白名单 QQ',
  everyone: '群内所有人',
}

const filteredGroups = computed(() => {
  const list = groupsData.value?.groups ?? []
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return list
  return list.filter((g) => g.name.toLowerCase().includes(q) || g.group_id.includes(q))
})

function formatTime(ms: number | null): string {
  if (!ms) return '—'
  return new Date(ms).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

function hydrate(cfg: AdminConfigResponseDTO, groups: AdminGroupsResponseDTO): void {
  const ob = cfg.config.onebot
  replyPaused.value = ob.reply_paused
  adminUserIdsText.value = ob.admin_user_ids.join(', ')
  privateReplyEnabled.value = ob.private_reply_enabled
  useCustomPrivateIds.value = ob.private_reply_user_ids !== null
  privateReplyUserIdsText.value = (ob.private_reply_user_ids ?? groups.startup_defaults.private_reply_user_ids).join(', ')
  defaultCooldown.value = String(ob.default_group_cooldown_seconds)
  defaultGroupDailyLimit.value = ob.default_group_daily_limit !== null ? String(ob.default_group_daily_limit) : ''
  defaultUserDailyLimit.value = ob.default_user_daily_limit !== null ? String(ob.default_user_daily_limit) : ''

  const nextDrafts: Record<string, GroupDraft> = {}
  for (const item of groups.groups) {
    nextDrafts[item.group_id] = {
      ingest_enabled: item.rule.ingest_enabled,
      initial_ingest_enabled: item.rule.ingest_enabled,
      reply_mode: item.rule.reply_mode,
      allowlistText: item.rule.reply_allowlist_user_ids.join(', '),
      cooldownText: item.rule.cooldown_seconds !== null ? String(item.rule.cooldown_seconds) : '',
      dailyLimitText: item.rule.daily_limit !== null ? String(item.rule.daily_limit) : '',
      userDailyLimitText: item.rule.user_daily_limit !== null ? String(item.rule.user_daily_limit) : '',
      modelId: item.rule.model_id ?? '',
    }
  }
  drafts.value = nextDrafts
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const [cfg, grp] = await Promise.all([adminApi.getConfig(), adminApi.groups()])
    configData.value = cfg
    groupsData.value = grp
    hydrate(cfg, grp)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

function parseIds(text: string): string[] {
  return text
    .split(/[\s,，]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

async function saveGlobalPolicy(): Promise<void> {
  savingGlobal.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.patchConfig({
      onebot: {
        reply_paused: replyPaused.value,
        admin_user_ids: parseIds(adminUserIdsText.value),
        private_reply_enabled: privateReplyEnabled.value,
        private_reply_user_ids: useCustomPrivateIds.value ? parseIds(privateReplyUserIdsText.value) : null,
        default_group_cooldown_seconds: parseOptionalNumber(defaultCooldown.value) ?? 15,
        default_group_daily_limit: parseOptionalNumber(defaultGroupDailyLimit.value),
        default_user_daily_limit: parseOptionalNumber(defaultUserDailyLimit.value),
      },
    })
    configData.value = res
    notice.value = `全局 QQ 机器人策略已保存（v${res.config.version}），无需重启即刻生效。`
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    savingGlobal.value = false
  }
}

async function saveGroupRule(item: AdminGroupItemDTO): Promise<void> {
  const draft = drafts.value[item.group_id]
  if (!draft) return
  savingGroupId.value = item.group_id
  error.value = ''
  notice.value = ''
  try {
    const patch: Record<string, unknown> = {
      reply_mode: draft.reply_mode,
      reply_allowlist_user_ids: parseIds(draft.allowlistText),
      cooldown_seconds: parseOptionalNumber(draft.cooldownText),
      daily_limit: parseOptionalNumber(draft.dailyLimitText),
      user_daily_limit: parseOptionalNumber(draft.userDailyLimitText),
      model_id: draft.modelId || null,
    }
    // 仅当用户显式改动采集开关时才下发 ingest_enabled，避免只改回复模式时覆盖 OneBot 启动采集白名单。
    if (draft.ingest_enabled !== draft.initial_ingest_enabled) {
      patch.ingest_enabled = draft.ingest_enabled
    }
    await adminApi.patchGroup(item.group_id, patch)
    notice.value = `群「${item.name}」（${item.group_id}）规则已热更新。`
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    savingGroupId.value = null
  }
}

async function addNewGroupRule(): Promise<void> {
  const gid = newGroupId.value.trim()
  if (!gid) return
  savingGroupId.value = gid
  error.value = ''
  notice.value = ''
  try {
    await adminApi.patchGroup(gid, { ingest_enabled: true, reply_mode: 'admins_only' })
    newGroupId.value = ''
    notice.value = `已添加群 ${gid}（默认开启采集 + 仅管理员可 @ 回复）。`
    await load()
    expandedGroupId.value = gid
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    savingGroupId.value = null
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-groups">
    <div class="admin-section-head">
      <div>
        <h2>群聊导入与权限管理</h2>
        <p class="admin-subtitle">按群控制实时采集开关、@小号 回复权限（仅自己 / 白名单 / 全员）、每日限流，以及查看各群入库与索引状态。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新群列表' }}
      </button>
    </div>

    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="notice" class="admin-banner success" role="status">{{ notice }}</div>

    <!-- 全局权限与私聊设置 -->
    <article class="admin-card">
      <div class="admin-card-head">
        <h3>全局 QQ 权限、私聊白名单与防刷护栏</h3>
        <label class="admin-switch-inline">
          <input v-model="replyPaused" type="checkbox" data-testid="admin-global-pause-checkbox" />
          <span>全局暂停所有 QQ 回复（熔断）</span>
        </label>
      </div>

      <form class="admin-form" @submit.prevent="saveGlobalPolicy">
        <div class="admin-form-grid">
          <label class="admin-field">
            <span>管理员 QQ 号（逗号或空格分隔）</span>
            <input
              v-model="adminUserIdsText"
              type="text"
              placeholder="例如：2813288477"
              data-testid="admin-qq-admins-input"
            />
            <small>群聊设为「仅管理员」或「指定白名单」时，管理员始终有权限提问。</small>
          </label>

          <label class="admin-field">
            <span>默认同群冷却（秒）</span>
            <input v-model="defaultCooldown" type="number" min="0" max="3600" />
          </label>

          <label class="admin-field">
            <span>默认单群每日回复上限</span>
            <input v-model="defaultGroupDailyLimit" type="number" min="1" placeholder="留空表示不限制" />
          </label>

          <label class="admin-field">
            <span>默认单人每日回复上限</span>
            <input v-model="defaultUserDailyLimit" type="number" min="1" placeholder="留空表示不限制" />
          </label>
        </div>

        <div class="admin-private-box">
          <label class="admin-switch-inline">
            <input v-model="privateReplyEnabled" type="checkbox" />
            <span>启用私聊问答（全库可查）</span>
          </label>
          <label class="admin-switch-inline">
            <input v-model="useCustomPrivateIds" type="checkbox" />
            <span>在后台覆盖私聊白名单 QQ 号</span>
          </label>
          <input
            v-if="useCustomPrivateIds"
            v-model="privateReplyUserIdsText"
            type="text"
            class="admin-inline-input"
            placeholder="允许私聊提问的 QQ 号，逗号分隔"
          />
        </div>

        <div class="admin-actions-row">
          <button type="submit" class="admin-btn primary" :disabled="savingGlobal" data-testid="admin-save-global-onebot">
            {{ savingGlobal ? '保存中…' : '保存全局权限与配额' }}
          </button>
        </div>
      </form>
    </article>

    <!-- 分群列表 -->
    <article class="admin-card">
      <div class="admin-card-head admin-card-head-wrap">
        <h3>分群采集状态与回复权限（{{ filteredGroups.length }}）</h3>
        <div class="admin-toolbar-inline">
          <input v-model="searchQuery" type="search" class="admin-search-input" placeholder="搜索群名或群号…" />
          <div class="admin-add-group">
            <input v-model="newGroupId" type="text" class="admin-search-input small" placeholder="新增群号…" />
            <button type="button" class="admin-btn secondary small" :disabled="!newGroupId.trim()" @click="addNewGroupRule">
              添加群
            </button>
          </div>
        </div>
      </div>

      <div v-if="filteredGroups.length" class="admin-group-list">
        <div
          v-for="item in filteredGroups"
          :key="item.group_id"
          class="admin-group-row"
          :data-testid="`admin-group-row-${item.group_id}`"
        >
          <div class="admin-group-main">
            <div class="admin-group-info">
              <div class="admin-group-title">
                <strong>{{ item.name }}</strong>
                <span class="admin-mono">{{ item.group_id }}</span>
                <span v-if="item.is_custom_rule" class="admin-pill">自定义规则</span>
              </div>
              <div class="admin-group-stats">
                <span>总消息 {{ item.message_count.toLocaleString('zh-CN') }}</span>
                <span>今日 +{{ item.today_message_count.toLocaleString('zh-CN') }}</span>
                <span>最新 {{ formatTime(item.latest_timestamp_ms) }}</span>
                <span>向量块 {{ item.semantic_chunk_count.toLocaleString('zh-CN') }}</span>
                <span>今日回复 {{ item.today_reply_count }} 次</span>
              </div>
            </div>

            <div v-if="drafts[item.group_id]" class="admin-group-controls">
              <label class="admin-switch-inline">
                <input v-model="drafts[item.group_id]!.ingest_enabled" type="checkbox" />
                <span>实时采集</span>
              </label>

              <select
                v-model="drafts[item.group_id]!.reply_mode"
                class="admin-compact-select"
                :data-testid="`admin-group-reply-mode-${item.group_id}`"
              >
                <option v-for="(label, mode) in replyModeLabels" :key="mode" :value="mode">{{ label }}</option>
              </select>

              <button
                type="button"
                class="admin-btn ghost small"
                @click="expandedGroupId = expandedGroupId === item.group_id ? null : item.group_id"
              >
                {{ expandedGroupId === item.group_id ? '收起高级' : '高级设置' }}
              </button>

              <button
                type="button"
                class="admin-btn primary small"
                :disabled="savingGroupId === item.group_id"
                :data-testid="`admin-group-save-${item.group_id}`"
                @click="saveGroupRule(item)"
              >
                {{ savingGroupId === item.group_id ? '保存中…' : '保存' }}
              </button>
            </div>
          </div>

          <div v-if="expandedGroupId === item.group_id && drafts[item.group_id]" class="admin-group-advanced">
            <div class="admin-form-grid">
              <label class="admin-field">
                <span>群内允许 @ 提问的白名单 QQ（白名单模式生效）</span>
                <input v-model="drafts[item.group_id]!.allowlistText" type="text" placeholder="多个 QQ 用逗号分隔" />
              </label>

              <label class="admin-field">
                <span>单群独立模型覆盖</span>
                <select v-model="drafts[item.group_id]!.modelId">
                  <option value="">沿用 QQ 机器人默认模型</option>
                  <option v-for="p in configData?.model_profiles ?? []" :key="p.id" :value="p.id">
                    {{ p.id }}（{{ p.model }}）
                  </option>
                </select>
              </label>

              <label class="admin-field">
                <span>单群冷却秒数（留空用默认）</span>
                <input v-model="drafts[item.group_id]!.cooldownText" type="number" min="0" max="3600" />
              </label>

              <label class="admin-field">
                <span>单群每日上限 / 单人每日上限</span>
                <div class="admin-pair-inputs">
                  <input v-model="drafts[item.group_id]!.dailyLimitText" type="number" min="1" placeholder="群日上限" />
                  <input v-model="drafts[item.group_id]!.userDailyLimitText" type="number" min="1" placeholder="人日上限" />
                </div>
              </label>
            </div>
          </div>
        </div>
      </div>
      <p v-else class="admin-muted">暂无匹配的群聊记录。</p>
    </article>
  </section>
</template>
