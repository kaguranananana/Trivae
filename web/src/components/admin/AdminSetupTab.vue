<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminConfigResponseDTO, AdminTabId, ImportBatchDiagnosticDTO, ImportResultDTO } from '@/types/admin'
import AdminModelsTab from './AdminModelsTab.vue'

const emit = defineEmits<{ navigate: [tab: AdminTabId]; ask: [sessionId: string] }>()
const step = ref(1)
const model = ref('')
const file = ref<File | null>(null)
const drag = ref(false)
const result = ref<ImportResultDTO | null>(null)
const busy = ref('')
const error = ref('')
const notice = ref('')
const diagnosticsOpen = ref(false)
const diagnosticsLoading = ref(false)
const diagnosticsError = ref('')
const diagnosticsTotal = ref(0)
const diagnosticsBatches = ref<ImportBatchDiagnosticDTO[]>([])

function selected(config: AdminConfigResponseDTO) {
  const web = config.effective_models.web
  model.value = web.status === 'ready' ? web.model || web.profile_id || '' : ''
  if (model.value) step.value = result.value ? 3 : 2
}

async function run(label: string, action: () => Promise<void>) {
  if (busy.value) return
  busy.value = label
  error.value = notice.value = ''
  try {
    await action()
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = ''
  }
}

onMounted(() => run('正在读取配置', async () => selected(await adminApi.getConfig())))

function choose(files?: FileList | null) {
  drag.value = false
  if (!files?.length || busy.value) return
  error.value = notice.value = ''
  file.value = null
  const item = files[0]!
  if (files.length !== 1 || !item.name.endsWith('.json')) error.value = '请一次选择一个 QCE .json 文件。'
  else if (item.size > 32 * 1024 * 1024) error.value = '文件超过 32 MiB，请按时间分段导出。'
  else file.value = item
}

function checkModel() {
  void run('正在测试网页模型', async () => {
    const { model: name } = await adminApi.checkWebModel()
    notice.value = `${name} 已返回文本。请在首次提问时核对检索结果。`
  })
}

function useExample() {
  const messages = ['周五的读书会在哪儿集合？', '下午三点在北门的山楂树下见。'].map((text, index) => ({
    id: `sample-${index}`, timestamp: 1797011200000 + index * 60000,
    sender: { uin: String(101 + index), name: ['林', '周'][index] },
    content: { text, elements: [{ type: 'text', data: { text } }] },
  }))
  const sample = { metadata: { version: '5.0.0' }, chatInfo: { name: '示例读书会', type: 'group', peerUid: 'demo-reading' }, messages }
  file.value = new File([JSON.stringify(sample)], '示例读书会.json', { type: 'application/json' })
  notice.value = '点击导入后，示例读书会的两条虚构消息会保存在当前数据库中。'
  error.value = ''
}

function upload() {
  const item = file.value
  if (!item) return
  void run('正在上传、导入并构建全文索引，请保持页面打开', async () => {
    result.value = await adminApi.importQce(item)
    file.value = null
    step.value = 3
  })
}

function rebuild() {
  void run('正在重建全文索引', async () => {
    const { indexed } = await adminApi.rebuildLexical()
    if (result.value) {
      result.value.indexed = indexed
      result.value.index_error = undefined
    }
    notice.value = `全文索引已更新，共 ${indexed} 条。`
  })
}

function nextFile() {
  step.value = 2
  result.value = null
  notice.value = error.value = ''
}

async function loadDiagnostics() {
  if (diagnosticsLoading.value || typeof adminApi.importDiagnostics !== 'function') return
  diagnosticsLoading.value = true
  diagnosticsError.value = ''
  try {
    const res = await adminApi.importDiagnostics(20)
    diagnosticsTotal.value = res.total
    diagnosticsBatches.value = res.batches
  } catch (err) {
    diagnosticsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    diagnosticsLoading.value = false
  }
}

function toggleDiagnostics() {
  diagnosticsOpen.value = !diagnosticsOpen.value
  if (diagnosticsOpen.value) void loadDiagnostics()
}
</script>

<template>
  <section class="admin-section setup" data-testid="setup">
    <div class="admin-section-head">
      <h2>开始与导入</h2>
      <span v-if="model" class="admin-pill accent">{{ model }}</span>
    </div>
    <ol class="steps" aria-label="首次使用">
      <li
        v-for="(label, i) in ['配置模型', '添加群聊', '核对原话']" :key="label"
          :aria-current="step === i + 1 ? 'step' : undefined"
      >
        <button type="button" :disabled="!!busy || (i === 2 && !result)" @click="step = i + 1">
          <span>{{ i + 1 }}</span>{{ label }}
        </button>
      </li>
    </ol>
    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="notice" class="admin-banner success" role="status">{{ notice }}</div>
    <p v-if="busy" role="status" class="admin-muted">{{ busy }}…</p>
    <template v-if="step === 1 && !busy">
      <p>在「我的模型」中补充密钥或添加模型，再选择网页模型并保存对话设置。提问时，相关消息会发给该服务。</p>
      <AdminModelsTab @selected="selected" />
      <button type="button" class="admin-btn secondary" @click="step = 2">{{ model ? '继续添加群聊' : '先导入，稍后配置模型' }} →</button>
    </template>
    <article v-else-if="step === 2" class="admin-card import-sheet">
      <div v-if="model" class="admin-actions-row">
        <button class="admin-btn secondary small" :disabled="!!busy" @click="checkModel">测试模型连接</button>
        <small>仅发送固定短句，可能产生费用。</small>
      </div>
      <h3>导入 QQ 聊天记录</h3>
      <p>用 <a href="https://github.com/shuakami/qq-chat-exporter" target="_blank" rel="noopener noreferrer">QQ Chat Exporter</a> 选择一个群和日期范围，导出 JSON，保留原文件名。</p>
      <label class="drop" :class="{ drag }" @dragover.prevent="drag = true" @dragleave="drag = false" @drop.prevent="choose($event.dataTransfer?.files)">
        <input
          type="file" accept=".json,application/json" aria-label="选择群聊 JSON" :disabled="!!busy"
          @change="choose(($event.target as HTMLInputElement).files); ($event.target as HTMLInputElement).value = ''"
        />
        <svg viewBox="0 0 48 48" width="48" height="48" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M10 5h18l10 10v22a4 4 0 0 1-4 4H22l-8 5v-5h-4a4 4 0 0 1-4-4V9a4 4 0 0 1 4-4Z" stroke-linejoin="round" />
          <path d="M28 5v10h10M22 34V18m-7 7 7-7 7 7" stroke-linejoin="round" stroke-linecap="round" />
        </svg>
        <strong>{{ file?.name || '选择文件，或拖到这里' }}</strong>
        <small>{{ file ? (file.size / 1024).toFixed(1) + ' KiB · 点击重新选择' : 'QCE V5 / 0.1.0 · 每次一个文件 · 最大 32 MiB' }}</small>
      </label>
      <button v-if="!file" class="example" :disabled="!!busy" @click="useExample">还没有文件？选用两条示例消息</button>
      <p>只导入获授权的记录。消息会写入当前服务的数据库，导入不调用对话模型。以后在这里追加新文件，重复消息会自动去重。</p>
      <button class="admin-btn primary" type="button" :disabled="!file || !!busy" @click="upload">导入并建立全文索引</button>
      <details>
        <summary>想实时接收新消息？</summary>
        <p>先按 README 启动 OneBot 接收端，连接 NapCat。仅采集明确开启的群。新库收到首条消息后，请在这里建一次全文索引。</p>
        <div class="admin-actions-row">
          <button class="admin-btn secondary" :disabled="!!busy" @click="emit('navigate', 'groups')">群聊与权限</button>
          <button class="admin-btn secondary" :disabled="!!busy" @click="rebuild">重建全文索引</button>
        </div>
      </details>
    </article>
    <article v-else-if="step === 3 && result" class="admin-card import-sheet" aria-live="polite">
      <h3>{{ result.name }}</h3>
      <p>共 {{ result.received }} 条，新增 {{ result.inserted }} 条，重复 {{ result.duplicates }} 条，补全 {{ result.enriched }} 条。</p>
      <div v-if="result.errors || result.conflicts" class="admin-banner error">
        {{ result.errors }} 条无法解析，{{ result.conflicts }} 条冲突。冲突保留已有消息，请检查导出内容。
      </div>
      <div v-if="result.index_error" class="admin-banner error">
        {{ result.index_error }}
        <button class="admin-btn secondary" :disabled="!!busy" @click="rebuild">重试建索引</button>
      </div>
      <template v-if="result.indexed !== null">
        <p>全文索引已更新。需要按语义查找时，可在「总览」更新向量索引。</p>
        <blockquote v-if="result.session_id === 'qq:demo-reading'">周五的读书会几点在哪里集合？请附上原话。</blockquote>
        <blockquote v-else>群里谁提过「一段你记得的原话」？请附上消息来源。</blockquote>
        <p v-if="result.session_id !== 'qq:demo-reading'">换成群里的真实短语，提问后点开引用，核对发言人、时间和原文。</p>
      </template>
      <div class="admin-actions-row">
        <button v-if="result.indexed !== null && model" class="admin-btn primary" @click="emit('ask', result.session_id)">在这个群里提问 →</button>
        <button v-else-if="!model" class="admin-btn primary" @click="step = 1">配置对话模型</button>
        <button class="admin-btn secondary" :disabled="!!busy" @click="nextFile">继续导入</button>
      </div>
    </article>

    <article class="admin-card import-sheet" data-testid="admin-import-diagnostics">
      <div class="admin-card-head">
        <h3>历史导入记录与诊断</h3>
        <div class="admin-actions-row">
          <button v-if="diagnosticsOpen" type="button" class="admin-btn ghost small" :disabled="diagnosticsLoading" @click="loadDiagnostics">
            {{ diagnosticsLoading ? '刷新中…' : '刷新' }}
          </button>
          <button type="button" class="admin-btn secondary small" data-testid="admin-toggle-import-diagnostics" @click="toggleDiagnostics">
            {{ diagnosticsOpen ? '收起记录' : '查看导入记录' }}
          </button>
        </div>
      </div>
      <template v-if="diagnosticsOpen">
        <div v-if="diagnosticsError" class="admin-banner error" role="alert">{{ diagnosticsError }}</div>
        <p v-else-if="diagnosticsLoading && !diagnosticsBatches.length" class="admin-muted">正在读取导入批次诊断…</p>
        <p v-else-if="!diagnosticsBatches.length" class="admin-muted">暂无历史导入记录。</p>
        <div v-else class="admin-steps-list">
          <p class="admin-muted">共 {{ diagnosticsTotal }} 个导入批次（展示最近 {{ diagnosticsBatches.length }} 条）</p>
          <div v-for="batch in diagnosticsBatches" :key="batch.batch_id" class="admin-step-card">
            <div class="admin-step-head">
              <strong>{{ batch.source_file }}</strong>
              <span class="admin-pill" :class="batch.error_count > 0 || batch.status !== 'completed' ? 'danger' : 'accent'">
                {{ batch.status }}
              </span>
              <span class="admin-mono ml-auto">{{ batch.started_at }}</span>
            </div>
            <p class="admin-muted">
              共 {{ batch.received_count }} 条 · 新增 {{ batch.inserted_count }} · 重复 {{ batch.duplicate_count }} · 冲突 {{ batch.conflict_count }} · 错误 {{ batch.error_count }}
            </p>
            <p v-if="batch.error_message" class="admin-profile-err">{{ batch.error_message }}</p>
            <details v-if="batch.errors.length">
              <summary>查看 {{ batch.errors.length }} 条解析报错明细</summary>
              <ul class="admin-diag-errors">
                <li v-for="err in batch.errors" :key="err.error_id">
                  <code>{{ err.error_code }}</code>：{{ err.error_message }}
                  <span v-if="err.raw_locator" class="admin-mono">（{{ err.raw_locator }}）</span>
                </li>
              </ul>
            </details>
          </div>
        </div>
      </template>
    </article>
  </section>
</template>

<style scoped>
.setup { align-items: stretch; }
.setup > button { align-self: flex-start; }
.steps { list-style: none; display: flex; padding: 0; margin: 0 0 8px; gap: 12px; }
.steps li { display: flex; flex: 1; gap: 12px; align-items: center; }
.steps li:last-child { flex: none; }
.steps li:not(:last-child)::after { content: ''; height: 1px; flex: 1; background: var(--border-strong); }
.steps button { display: flex; align-items: center; gap: 7px; color: var(--ink-secondary); font-size: 14px; }
.steps span { display: grid; place-items: center; width: 26px; height: 26px; border: 1px solid var(--border-strong); border-radius: 50%; }
.steps [aria-current] span { background: var(--accent); color: white; border-color: transparent; }
.steps [aria-current] button { color: var(--accent); font-weight: 600; }
.import-sheet { width: min(100%, 740px); align-self: center; padding: clamp(16px, 4vw, 36px); overflow-wrap: anywhere; }
.setup p, summary { color: var(--ink-secondary); font-size: 14px; line-height: 1.7; }
.drop { display: flex; flex-direction: column; align-items: center; gap: 10px; border: 1px dashed var(--accent); border-radius: 12px; padding: 36px 12px; cursor: pointer; background: var(--paper-canvas); text-align: center; }
.drop:focus-within, .drop:hover, .drop.drag { background: var(--accent-soft); outline: 2px solid var(--accent); }
.drop input { position: absolute; width: 1px; height: 1px; opacity: 0; }
.drop svg { color: #b45436; }
.drop small { color: var(--ink-secondary); }
.example { color: var(--accent); font-size: 14px; text-decoration: underline; cursor: pointer; }
.import-sheet summary { cursor: pointer; }
.import-sheet a, summary { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.import-sheet details { border-top: 1px solid var(--border-subtle); padding-top: 14px; }
.import-sheet details p { margin: 10px 0; }
.import-sheet blockquote { padding: 16px; border-left: 3px solid var(--accent); background: var(--accent-soft); }
.admin-diag-errors { margin: 8px 0 0; padding-left: 18px; font-size: 12.5px; color: var(--danger); display: flex; flex-direction: column; gap: 4px; }
@media (max-width: 560px) {
  .steps, .steps li { gap: 4px; justify-content: space-between; }
  .steps button { flex-direction: column; font-size: 12px; }
  .steps li:not(:last-child)::after { margin-bottom: 22px; }
}
</style>
