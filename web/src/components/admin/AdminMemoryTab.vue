<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type {
  AdminMemoryDetailResponseDTO,
  MemoryDistillRunDTO,
  MemoryEntryDTO,
  MemoryKind,
  MemoryStatus,
} from '@/types/admin'

const initialized = ref(false)
const total = ref(0)
const sessions = ref<Array<{ session_id: string; name: string }>>([])
const items = ref<MemoryEntryDTO[]>([])
const recentRuns = ref<MemoryDistillRunDTO[]>([])
const loading = ref(false)
const error = ref('')
const notice = ref('')

const sessionFilter = ref('')
const statusFilter = ref('')
const kindFilter = ref('')
const searchQuery = ref('')

const selectedId = ref<string | null>(null)
const detail = ref<AdminMemoryDetailResponseDTO | null>(null)
const detailLoading = ref(false)
const detailError = ref('')
const actionBusy = ref(false)

const kindLabels: Record<MemoryKind, string> = {
  dynamic: '快消动态',
  practice: '实战经验',
  discussion: '争议共识',
  glossary: '群黑话',
  rule: '群规矩',
}

const statusLabels: Record<MemoryStatus, string> = {
  active: '生效中',
  draft: '草稿',
  superseded: '已被替代',
  expired: '已过期',
  archived: '已归档',
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
}

function formatTtl(days: number | null): string {
  return days === null ? '常青（不按天过期）' : `${days} 天`
}

let listRequest = 0
let detailRequest = 0

async function loadList(): Promise<void> {
  const req = ++listRequest
  loading.value = true
  error.value = ''
  try {
    const res = await adminApi.memoryEntries({
      session_id: sessionFilter.value || undefined,
      status: statusFilter.value || undefined,
      kind: kindFilter.value || undefined,
      query: searchQuery.value || undefined,
      limit: 80,
    })
    if (req !== listRequest) return
    initialized.value = res.initialized
    total.value = res.total
    sessions.value = res.sessions
    items.value = res.items
    recentRuns.value = res.recent_runs
    const active = res.items.find(item => item.entry_id === selectedId.value) ?? res.items[0]
    if (active) void selectEntry(active.entry_id)
    else {
      detailRequest++
      selectedId.value = null
      detail.value = null
      detailError.value = ''
    }
  } catch (err) {
    if (req !== listRequest) return
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (req === listRequest) loading.value = false
  }
}

async function selectEntry(entryId: string): Promise<void> {
  const req = ++detailRequest
  selectedId.value = entryId
  detailLoading.value = true
  detailError.value = ''
  try {
    const res = await adminApi.memoryDetail(entryId)
    if (req === detailRequest) detail.value = res
  } catch (err) {
    if (req !== detailRequest) return
    detail.value = null
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (req === detailRequest) detailLoading.value = false
  }
}

async function handleExpire(): Promise<void> {
  if (actionBusy.value) return
  actionBusy.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.expireMemories()
    notice.value = res.initialized ? `过期扫描完成，共清理 ${res.expired} 条超期卡片。` : '尚未初始化长期记忆库。'
    await loadList()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    actionBusy.value = false
  }
}

async function handleSetStatus(entryId: string, status: 'active' | 'archived'): Promise<void> {
  if (actionBusy.value) return
  actionBusy.value = true
  error.value = ''
  notice.value = ''
  try {
    await adminApi.setMemoryStatus(entryId, status)
    notice.value = status === 'active' ? '卡片已发布生效。' : '卡片已停用归档。'
    await loadList()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    actionBusy.value = false
  }
}

async function handleRollback(revisionId: number): Promise<void> {
  if (actionBusy.value) return
  actionBusy.value = true
  error.value = ''
  notice.value = ''
  try {
    await adminApi.rollbackMemoryRevision(revisionId)
    notice.value = `已回滚到变更 #${revisionId} 之前的状态。`
    await loadList()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    actionBusy.value = false
  }
}

onMounted(() => {
  void loadList()
})
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-memory">
    <div class="admin-section-head">
      <div>
        <h2>长期记忆</h2>
        <p class="admin-subtitle">查看群聊自动沉淀的知识卡片、争议共识与黑话，支持按天过期清理、发布归档与一键回滚。</p>
      </div>
      <div class="admin-actions-row">
        <button
          type="button"
          class="admin-btn secondary"
          :disabled="actionBusy || !initialized"
          data-testid="admin-memory-expire-btn"
          @click="handleExpire"
        >
          清理过期卡片
        </button>
        <button type="button" class="admin-btn secondary" :disabled="loading" @click="loadList">
          {{ loading ? '刷新中…' : '刷新列表' }}
        </button>
      </div>
    </div>

    <div class="admin-filter-bar">
      <select v-model="sessionFilter" class="admin-compact-select" data-testid="admin-memory-session-filter" @change="loadList">
        <option value="">全部群聊</option>
        <option v-for="s in sessions" :key="s.session_id" :value="s.session_id">{{ s.name }}</option>
      </select>

      <select v-model="statusFilter" class="admin-compact-select" data-testid="admin-memory-status-filter" @change="loadList">
        <option value="">全部状态</option>
        <option value="active">生效中</option>
        <option value="draft">草稿</option>
        <option value="superseded">已被替代</option>
        <option value="expired">已过期</option>
        <option value="archived">已归档</option>
      </select>

      <select v-model="kindFilter" class="admin-compact-select" @change="loadList">
        <option value="">全部类型</option>
        <option value="dynamic">快消动态</option>
        <option value="practice">实战经验</option>
        <option value="discussion">争议共识</option>
        <option value="glossary">群黑话</option>
        <option value="rule">群规矩</option>
      </select>

      <form class="admin-search-form" @submit.prevent="loadList">
        <input
          v-model="searchQuery"
          type="search"
          class="admin-search-input"
          placeholder="搜索卡片标题、结论或要点…"
        />
        <button type="submit" class="admin-btn secondary small">筛选</button>
      </form>
      <span class="admin-muted">
        {{ total > items.length ? `显示 ${items.length} / 共 ${total} 条` : `共 ${total} 条` }}
      </span>
    </div>

    <div v-if="notice" class="admin-banner ok" role="status">{{ notice }}</div>
    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>

    <div v-if="!loading && !initialized" class="admin-card" data-testid="admin-memory-uninitialized">
      <h3>尚未生成长期记忆库</h3>
      <p class="admin-muted">
        当前数据库尚未运行过记忆蒸馏。请在服务器运行 <code>trivae memory distill-all --days 7 --expire</code>
        或启用每日定时任务 <code>trivae-memory-distill.timer</code>，生成后将在此自动展示。
      </p>
    </div>

    <div v-else class="admin-trace-split">
      <!-- 左侧卡片列表 -->
      <div class="admin-trace-list" data-testid="admin-memory-list">
        <button
          v-for="item in items"
          :key="item.entry_id"
          type="button"
          class="admin-trace-item"
          :class="{ active: selectedId === item.entry_id }"
          :data-testid="`admin-memory-item-${item.entry_id}`"
          @click="selectEntry(item.entry_id)"
        >
          <div class="admin-trace-item-top">
            <span class="admin-pill accent">{{ kindLabels[item.kind] || item.kind }}</span>
            <span class="admin-muted">{{ item.session_name || item.session_id }}</span>
            <span
              class="admin-status-tag ml-auto"
              :class="item.status === 'active' && !item.stale ? 'ok' : 'err'"
            >
              {{ item.status === 'active' && item.stale ? '已超保鲜期' : (statusLabels[item.status] || item.status) }}
            </span>
          </div>
          <div class="admin-trace-query">{{ item.title }}</div>
          <div class="admin-trace-meta">
            <span>截至 {{ item.as_of }}</span>
            <span>来源 {{ item.source_message_ids.length }} 条</span>
            <span class="ml-auto">{{ item.ttl_days === null ? '常青' : `${item.ttl_days}天` }}</span>
          </div>
        </button>

        <p v-if="!loading && !items.length" class="admin-muted admin-empty-box">暂无符合条件的长期记忆卡片。</p>
      </div>

      <!-- 右侧详情与变更回滚 -->
      <article class="admin-card admin-trace-detail" data-testid="admin-memory-detail">
        <div v-if="detailLoading" class="admin-muted">正在加载记忆详情…</div>
        <div v-else-if="detailError" class="admin-banner error">{{ detailError }}</div>
        <template v-else-if="detail">
          <div class="admin-card-head">
            <div>
              <div class="admin-trace-badges">
                <span class="admin-pill accent">{{ kindLabels[detail.entry.kind] || detail.entry.kind }}</span>
                <span class="admin-pill">{{ statusLabels[detail.entry.status] || detail.entry.status }}</span>
                <span class="admin-muted">{{ detail.entry.session_name || detail.entry.session_id }}</span>
                <span class="admin-mono">{{ detail.entry.entry_id }}</span>
              </div>
              <h3 class="admin-detail-question">{{ detail.entry.title }}</h3>
            </div>
            <div class="admin-actions-row">
              <button
                v-if="detail.entry.status === 'draft' || detail.entry.status === 'archived' || detail.entry.status === 'expired'"
                type="button"
                class="admin-btn primary small"
                :disabled="actionBusy"
                data-testid="admin-memory-publish-btn"
                @click="handleSetStatus(detail.entry.entry_id, 'active')"
              >
                发布生效
              </button>
              <button
                v-if="detail.entry.status === 'active' || detail.entry.status === 'draft'"
                type="button"
                class="admin-btn ghost small"
                :disabled="actionBusy"
                data-testid="admin-memory-archive-btn"
                @click="handleSetStatus(detail.entry.entry_id, 'archived')"
              >
                停用归档
              </button>
            </div>
          </div>

          <div class="admin-metrics-strip">
            <div><span>截至日期</span><strong>{{ detail.entry.as_of }}</strong></div>
            <div><span>保鲜期</span><strong>{{ formatTtl(detail.entry.ttl_days) }}</strong></div>
            <div><span>原消息依据</span><strong>{{ detail.entry.source_message_ids.length }} 条</strong></div>
            <div><span>替代指向</span><strong class="admin-mono">{{ detail.entry.superseded_by || '—' }}</strong></div>
          </div>

          <div class="admin-answer-box">
            <h4>核心结论</h4>
            <p>{{ detail.entry.conclusion }}</p>
          </div>

          <div class="admin-steps-section">
            <h4>关键要点</h4>
            <ul class="admin-memory-points">
              <li v-for="(pt, idx) in detail.entry.points" :key="idx">{{ pt }}</li>
            </ul>
          </div>

          <div v-if="detail.entry.discussion" class="admin-steps-section">
            <h4>多方观点与共识</h4>
            <div class="admin-steps-list">
              <div v-for="(side, idx) in detail.entry.discussion.sides" :key="idx" class="admin-step-card">
                <div class="admin-step-head"><strong>{{ side.label }}</strong></div>
                <ul class="admin-memory-points">
                  <li v-for="(r, rIdx) in side.reasons" :key="rIdx">{{ r }}</li>
                </ul>
              </div>
            </div>
            <p class="admin-muted">
              <strong>本群共识：</strong>{{ detail.entry.discussion.consensus || '暂无共识' }}
            </p>
          </div>

          <div class="admin-steps-section">
            <h4>原始消息溯源（{{ detail.entry.source_message_ids.length }}）</h4>
            <div class="admin-trace-badges">
              <span v-for="mid in detail.entry.source_message_ids" :key="mid" class="admin-mono admin-pill">{{ mid }}</span>
            </div>
          </div>

          <div class="admin-steps-section">
            <h4>变更与回滚记录</h4>
            <div v-if="detail.revisions.length" class="admin-steps-list">
              <div v-for="rev in detail.revisions" :key="rev.revision_id" class="admin-step-card">
                <div class="admin-step-head">
                  <span class="admin-step-kind">{{ rev.action }}</span>
                  <strong>#{{ rev.revision_id }} · {{ rev.summary }}</strong>
                  <span class="admin-mono ml-auto">{{ formatDateTime(rev.created_at) }}</span>
                  <button
                    type="button"
                    class="admin-btn ghost small"
                    :disabled="actionBusy"
                    :data-testid="`admin-memory-rollback-${rev.revision_id}`"
                    @click="handleRollback(rev.revision_id)"
                  >
                    回滚到此之前
                  </button>
                </div>
              </div>
            </div>
            <p v-else class="admin-muted">暂无历史变更记录。</p>
          </div>
        </template>
        <p v-else class="admin-muted admin-empty-box">点击左侧任意一条记忆卡片，查看详情、原始依据与回滚记录。</p>
      </article>
    </div>

    <div v-if="recentRuns.length" class="admin-card">
      <h3>最近蒸馏运行记录</h3>
      <div class="admin-steps-list">
        <div v-for="run in recentRuns" :key="run.run_id" class="admin-step-card">
          <div class="admin-step-head">
            <strong>{{ run.session_name || run.session_id }}</strong>
            <span class="admin-muted">
              扫 {{ run.scanned_messages }} 条 → 选 {{ run.processed_episodes }}/{{ run.candidate_episodes }} 段
              · 新建 {{ run.created_count }} / 更新 {{ run.updated_count }} / 替代 {{ run.superseded_count }} / 跳过 {{ run.skipped_count }}
            </span>
            <span class="admin-mono ml-auto">{{ formatDateTime(run.created_at) }}</span>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.admin-memory-points {
  margin: 0.4rem 0 0;
  padding-left: 1.25rem;
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
}
</style>
