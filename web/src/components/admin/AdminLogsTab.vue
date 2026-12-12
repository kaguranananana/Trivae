<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminEventDTO, AdminUsageResponseDTO } from '@/types/admin'

const days = ref(7)
const usage = ref<AdminUsageResponseDTO | null>(null)
const events = ref<AdminEventDTO[]>([])
const levelFilter = ref('')
const loading = ref(false)
const error = ref('')

const channelLabels: Record<string, string> = {
  web: 'Web 网页',
  qq_group: 'QQ 群聊',
  qq_private: 'QQ 私聊',
}

function formatTime(ms: number): string {
  return new Date(ms).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

let generation = 0

async function load(): Promise<void> {
  const request = ++generation
  loading.value = true
  error.value = ''
  try {
    const [u, e] = await Promise.all([
      adminApi.usage(days.value),
      adminApi.events({ limit: 80, level: levelFilter.value || undefined }),
    ])
    if (request !== generation) return
    usage.value = u
    events.value = e.items
  } catch (err) {
    if (request !== generation) return
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (request === generation) loading.value = false
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-logs">
    <div class="admin-section-head">
      <div>
        <h2>用量与日志</h2>
        <p class="admin-subtitle">查看各渠道和模型的调用次数、Token 消耗及运行事件。</p>
      </div>
      <div class="admin-toolbar-inline">
        <select v-model.number="days" class="admin-compact-select" @change="load">
          <option :value="7">近 7 天</option>
          <option :value="14">近 14 天</option>
          <option :value="30">近 30 天</option>
        </select>
        <button type="button" class="admin-btn secondary" :disabled="loading" @click="load">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </div>

    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>

    <div v-if="usage" class="admin-two-col">
      <article class="admin-card">
        <div class="admin-card-head">
          <h3>按渠道与模型分布（近 {{ usage.days }} 天）</h3>
        </div>
        <div class="admin-table-wrap">
          <table class="admin-table">
            <thead>
              <tr>
                <th>渠道</th>
                <th>查询</th>
                <th>失败</th>
                <th>输入 Token</th>
                <th>输出 Token</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in usage.by_channel" :key="row.channel">
                <td>{{ channelLabels[row.channel] || row.channel }}</td>
                <td>{{ row.queries }}</td>
                <td :class="{ 'is-danger': row.errors > 0 }">{{ row.errors }}</td>
                <td>{{ row.input_tokens.toLocaleString('zh-CN') }}</td>
                <td>{{ row.output_tokens.toLocaleString('zh-CN') }}</td>
              </tr>
              <tr v-if="!usage.by_channel.length">
                <td colspan="5" class="admin-muted">暂无查询记录</td>
              </tr>
            </tbody>
          </table>
        </div>

        <h4 class="admin-sub-heading">按模型统计</h4>
        <div class="admin-table-wrap">
          <table class="admin-table">
            <thead>
              <tr>
                <th>模型</th>
                <th>查询</th>
                <th>输入 Token</th>
                <th>缓存 Token</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in usage.by_model" :key="row.model">
                <td class="admin-mono">{{ row.model }}</td>
                <td>{{ row.queries }}</td>
                <td>{{ row.input_tokens.toLocaleString('zh-CN') }}</td>
                <td>{{ (row.cached_tokens ?? 0).toLocaleString('zh-CN') }}</td>
              </tr>
              <tr v-if="!usage.by_model.length">
                <td colspan="4" class="admin-muted">暂无模型调用记录</td>
              </tr>
            </tbody>
          </table>
        </div>
      </article>

      <article class="admin-card">
        <div class="admin-card-head">
          <h3>按日调用趋势</h3>
        </div>
        <div class="admin-table-wrap">
          <table class="admin-table">
            <thead>
              <tr>
                <th>日期</th>
                <th>总查询</th>
                <th>失败</th>
                <th>输入 Token</th>
                <th>输出 Token</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in usage.by_day" :key="row.date">
                <td class="admin-mono">{{ row.date }}</td>
                <td>{{ row.queries }}</td>
                <td :class="{ 'is-danger': row.errors > 0 }">{{ row.errors }}</td>
                <td>{{ row.input_tokens.toLocaleString('zh-CN') }}</td>
                <td>{{ row.output_tokens.toLocaleString('zh-CN') }}</td>
              </tr>
              <tr v-if="!usage.by_day.length">
                <td colspan="5" class="admin-muted">暂无按日数据</td>
              </tr>
            </tbody>
          </table>
        </div>
      </article>
    </div>

    <article class="admin-card">
      <div class="admin-card-head">
        <h3>系统运行事件流（最近 {{ events.length }} 条）</h3>
        <select v-model="levelFilter" class="admin-compact-select" @change="load">
          <option value="">全部级别</option>
          <option value="info">普通（info）</option>
          <option value="warning">警告（warning）</option>
          <option value="error">错误（error）</option>
        </select>
      </div>

      <ul v-if="events.length" class="admin-event-full-list" data-testid="admin-events-list">
        <li v-for="ev in events" :key="ev.event_id" class="admin-event-row">
          <span class="admin-event-dot" :class="ev.level" />
          <span class="admin-pill">{{ ev.category }}</span>
          <span class="admin-event-msg">{{ ev.message }}</span>
          <span class="admin-mono admin-event-time">{{ formatTime(ev.created_at_ms) }}</span>
        </li>
      </ul>
      <p v-else class="admin-muted">暂无系统事件记录。</p>
    </article>
  </section>
</template>
