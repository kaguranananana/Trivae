<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useEventListener } from '@vueuse/core'
import { api } from '@/api/client'
import { errorMessage } from '@/api/http'
import DigestOpsBar from '@/components/digest/DigestOpsBar.vue'
import DigestTopicCard from '@/components/digest/DigestTopicCard.vue'
import { useDigestOps } from '@/composables/useDigestOps'
import type { DigestDetailDTO, DigestSummaryDTO, DigestTopicItemDTO } from '@/types/contracts'
import { digestStatusLabel } from '@/utils/format'
import { isDigestUrl, readDigestIdFromUrl, writeDigestUrl } from '@/utils/url'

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

let detailSeq = 0

const categoryOptions = [
  { id: 'all', label: '全部' },
  { id: 'tools', label: '项目与资料' },
  { id: 'practice', label: '实操与踩坑' },
  { id: 'career', label: '招聘与面试' },
  { id: 'discussion', label: '方法讨论' },
]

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
    listError.value = errorMessage(err)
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
    detailError.value = errorMessage(err)
  } finally {
    if (seq === detailSeq) loadingDetail.value = false
  }
}

const {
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
} = useDigestOps(loadList)

async function refreshAll(): Promise<void> {
  await Promise.all([loadList(), opsAllowed.value ? refreshOpsStatus() : Promise.resolve()])
}

function askFollowUp(item: DigestTopicItemDTO): void {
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

    <DigestOpsBar
      v-if="opsAllowed && opsStatus"
      v-model:target-date="targetDate"
      v-model:show-runs-panel="showRunsPanel"
      v-model:prefs-draft="prefsDraft"
      :ops-status="opsStatus"
      :ops-busy="opsBusy"
      :ops-notice="opsNotice"
      :ops-error="opsError"
      :is-local-job-busy="isLocalJobBusy"
      :is-job-busy="isJobBusy"
      :now-ms="nowMs"
      :saved-preferences="savedPreferences"
      :saving-prefs="savingPrefs"
      :toggling-schedule="togglingSchedule"
      @preview="triggerPreview"
      @run="triggerFormalRun"
      @resume="resumeRun"
      @send="sendRun"
      @dismiss="dismissRun"
      @select-run="selectRun"
      @save-prefs="savePreferences"
      @clear-prefs="clearPreferences"
      @toggle-schedule="toggleSchedulePaused"
      @open-admin="emit('openAdmin', $event)"
    />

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
                {{ digestStatusLabel(entry.status) }}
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
            <DigestTopicCard
              v-for="item in filteredItems"
              :key="item.index"
              :item="item"
              @ask="askFollowUp"
            />
          </div>
        </template>
      </main>
    </div>
  </div>
</template>
