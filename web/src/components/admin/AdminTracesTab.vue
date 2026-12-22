<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminTraceDetailDTO, AdminTraceSummaryDTO } from '@/types/admin'

const items = ref<AdminTraceSummaryDTO[]>([])
const total = ref(0)
const loading = ref(false)
const error = ref('')

const channelFilter = ref('')
const statusFilter = ref('')
const searchQuery = ref('')

const selectedId = ref<string | null>(null)
const detail = ref<AdminTraceDetailDTO | null>(null)
const detailLoading = ref(false)
const detailError = ref('')
const exportingView = ref<'transcript' | 'raw' | null>(null)

const channelLabels: Record<string, string> = {
  web: 'Web',
  qq_group: 'QQ 群聊',
  qq_private: 'QQ 私聊',
}

function isSuccessOutcome(outcome: string): boolean {
  return outcome === 'ok' || outcome === 'partial' || outcome === 'completed'
}

function outcomeLabel(outcome: string): string {
  if (outcome === 'ok' || outcome === 'completed') return '成功'
  if (outcome === 'partial') return '部分完成'
  if (outcome === 'aborted') return '已中止'
  if (outcome === 'error' || outcome === 'failed') return '失败'
  return outcome
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function formatJson(val: unknown): string {
  if (val === null || val === undefined) return ''
  if (typeof val === 'string') return val
  try {
    return JSON.stringify(val, null, 2)
  } catch {
    return String(val)
  }
}

let listRequest = 0
let detailRequest = 0

async function loadList(): Promise<void> {
  const request = ++listRequest
  loading.value = true
  error.value = ''
  try {
    const res = await adminApi.traces({
      limit: 50,
      channel: channelFilter.value || undefined,
      status: statusFilter.value || undefined,
      query: searchQuery.value || undefined,
    })
    if (request !== listRequest) return
    items.value = res.items
    total.value = res.total
    const active = res.items.find(item => item.trace_id === selectedId.value) ?? res.items[0]
    if (active) void selectTrace(active.trace_id)
    else {
      detailRequest++
      detailLoading.value = false
      detailError.value = ''
      selectedId.value = detail.value = null
    }
  } catch (err) {
    if (request !== listRequest) return
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (request === listRequest) loading.value = false
  }
}

async function selectTrace(traceId: string): Promise<void> {
  const request = ++detailRequest
  selectedId.value = traceId
  detailLoading.value = true
  detailError.value = ''
  try {
    const result = await adminApi.traceDetail(traceId)
    if (request === detailRequest) detail.value = result
  } catch (err) {
    if (request !== detailRequest) return
    detail.value = null
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (request === detailRequest) detailLoading.value = false
  }
}

async function exportTrace(traceId: string, view: 'transcript' | 'raw'): Promise<void> {
  if (exportingView.value) return
  exportingView.value = view
  detailError.value = ''
  try {
    const url = adminApi.traceExportUrl(traceId, view)
    const response = await fetch(url, { credentials: 'same-origin' })
    if (!response.ok) throw new Error(`导出失败（${response.status}）`)
    const blob = await response.blob()
    const objectUrl = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = `${traceId}.${view}.log`
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(objectUrl)
  } catch (err) {
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    exportingView.value = null
  }
}

onMounted(() => {
  void loadList()
})
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-traces">
    <div class="admin-section-head">
      <div>
        <h2>查询详情</h2>
        <p class="admin-subtitle">按渠道或关键词查找提问，查看检索过程、工具调用和最终回答。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="loading" @click="loadList">
        {{ loading ? '刷新中…' : '刷新列表' }}
      </button>
    </div>

    <div class="admin-filter-bar">
      <select v-model="channelFilter" class="admin-compact-select" data-testid="admin-trace-channel-filter" @change="loadList">
        <option value="">全部渠道</option>
        <option value="web">Web 网页</option>
        <option value="qq_group">QQ 群聊</option>
        <option value="qq_private">QQ 私聊</option>
      </select>

      <select v-model="statusFilter" class="admin-compact-select" @change="loadList">
        <option value="">全部结果</option>
        <option value="ok">成功 / 部分完成</option>
        <option value="error">失败 / 中止</option>
      </select>

      <form class="admin-search-form" @submit.prevent="loadList">
        <input
          v-model="searchQuery"
          type="search"
          class="admin-search-input"
          placeholder="搜索提问内容、群号、用户 QQ 或 Trace ID…"
        />
        <button type="submit" class="admin-btn secondary small">筛选</button>
      </form>
      <span class="admin-muted">共 {{ total }} 条</span>
    </div>

    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>

    <div class="admin-trace-split">
      <!-- 左侧列表 -->
      <div class="admin-trace-list" data-testid="admin-trace-list">
        <button
          v-for="item in items"
          :key="item.trace_id"
          type="button"
          class="admin-trace-item"
          :class="{ active: selectedId === item.trace_id }"
          :data-testid="`admin-trace-item-${item.trace_id}`"
          @click="selectTrace(item.trace_id)"
        >
          <div class="admin-trace-item-top">
            <span class="admin-pill" :class="item.channel === 'web' ? '' : 'accent'">
              {{ channelLabels[item.channel] || item.channel }}
            </span>
            <span v-if="item.group_id" class="admin-mono">群 {{ item.group_id }}</span>
            <span v-else-if="item.user_id" class="admin-mono">QQ {{ item.user_id }}</span>
            <span
              class="admin-status-tag ml-auto"
              :class="isSuccessOutcome(item.terminal_outcome) ? 'ok' : 'err'"
            >
              {{ outcomeLabel(item.terminal_outcome) }}
            </span>
          </div>
          <div class="admin-trace-query">{{ item.query || '（无提问正文）' }}</div>
          <div class="admin-trace-meta">
            <span>{{ item.model || '—' }}</span>
            <span>工具 {{ item.tool_count }}</span>
            <span>{{ formatDuration(item.duration_ms) }}</span>
            <span v-if="item.cache_hit_rate !== null">缓存 {{ Math.round(item.cache_hit_rate * 100) }}%</span>
            <span class="ml-auto">{{ formatDateTime(item.started_at) }}</span>
          </div>
        </button>

        <p v-if="!loading && !items.length" class="admin-muted admin-empty-box">暂无符合条件的查询 Trace。</p>
      </div>

      <!-- 右侧深度透视 -->
      <article class="admin-card admin-trace-detail" data-testid="admin-trace-detail">
        <div v-if="detailLoading" class="admin-muted">正在加载 Trace 详情…</div>
        <div v-else-if="detailError" class="admin-banner error">{{ detailError }}</div>
        <template v-else-if="detail">
          <div class="admin-card-head">
            <div>
              <div class="admin-trace-badges">
                <span class="admin-pill accent">{{ channelLabels[detail.channel] || detail.channel }}</span>
                <span v-if="detail.group_id" class="admin-mono">群 {{ detail.group_id }}</span>
                <span v-if="detail.user_id" class="admin-mono">提问人 {{ detail.user_id }}</span>
                <span class="admin-mono">{{ detail.trace_id }}</span>
              </div>
              <h3 class="admin-detail-question">{{ detail.query || '（无提问内容）' }}</h3>
            </div>
            <div class="admin-actions-row">
              <button
                type="button"
                class="admin-btn secondary small"
                :disabled="exportingView !== null"
                data-testid="admin-trace-export-transcript"
                @click="exportTrace(detail.trace_id, 'transcript')"
              >
                {{ exportingView === 'transcript' ? '导出中…' : '导出可读日志' }}
              </button>
              <button
                type="button"
                class="admin-btn ghost small"
                :disabled="exportingView !== null"
                data-testid="admin-trace-export-raw"
                @click="exportTrace(detail.trace_id, 'raw')"
              >
                {{ exportingView === 'raw' ? '导出中…' : '导出原始事件' }}
              </button>
            </div>
          </div>

          <div class="admin-metrics-strip">
            <div><span>模型</span><strong>{{ detail.models.join(', ') || '—' }}</strong></div>
            <div><span>耗时</span><strong>{{ formatDuration(detail.duration_ms) }}</strong></div>
            <div><span>模型轮数 / 工具</span><strong>{{ detail.model_turns }} 轮 / {{ detail.tool_count }} 次</strong></div>
            <div><span>输入 / 输出 Token</span><strong>{{ detail.usage.input_tokens.toLocaleString('zh-CN') }} / {{ detail.usage.output_tokens.toLocaleString('zh-CN') }}</strong></div>
            <div>
              <span>Cache 命中</span>
              <strong>{{ detail.usage.cache_hit_rate !== null ? `${Math.round(detail.usage.cache_hit_rate * 100)}%` : '—' }}</strong>
            </div>
          </div>

          <div class="admin-steps-section">
            <h4>执行时间线（思考、工具调用与校准）</h4>
            <div v-if="detail.steps.length" class="admin-steps-list">
              <div v-for="step in detail.steps" :key="`${step.sequence}-${step.kind}-${step.title}`" class="admin-step-card" :class="step.kind">
                <div class="admin-step-head">
                  <span class="admin-step-kind">{{ step.kind }}</span>
                  <strong>{{ step.title }}</strong>
                  <span v-if="step.duration_ms !== null" class="admin-mono ml-auto">{{ formatDuration(step.duration_ms) }}</span>
                </div>
                <p v-if="step.text" class="admin-step-text">{{ step.text }}</p>
                <pre v-if="step.arguments" class="admin-code-block">入参：{{ formatJson(step.arguments) }}</pre>
                <pre v-if="step.result" class="admin-code-block">结果：{{ formatJson(step.result) }}</pre>
                <pre v-if="step.detail && Object.keys(step.detail).length" class="admin-code-block">{{ formatJson(step.detail) }}</pre>
              </div>
            </div>
            <p v-else class="admin-muted">此 Trace 无记录的中间步骤（事件数 {{ detail.event_count }}）。</p>
          </div>

          <div v-if="detail.final_answer" class="admin-answer-box">
            <h4>最终回复</h4>
            <pre class="admin-answer-text">{{ detail.final_answer }}</pre>
          </div>
        </template>
        <p v-else class="admin-muted admin-empty-box">点击左侧任意一条查询记录，查看完整的思考过程与工具调用明细。</p>
      </article>
    </div>
  </section>
</template>
