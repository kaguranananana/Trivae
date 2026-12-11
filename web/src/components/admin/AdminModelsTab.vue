<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { adminApi } from '@/api/admin'
import type { AdminConfigResponseDTO } from '@/types/admin'

const data = ref<AdminConfigResponseDTO | null>(null)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const notice = ref('')

const webModelId = ref<string>('')
const onebotModelId = ref<string>('')
const maxToolRounds = ref<string | number>('')
const reasoningEffort = ref<string>('')
const calibrationMode = ref<'default' | 'on' | 'off'>('default')

function parseOptionalNumber(raw: string | number | null | undefined): number | null {
  const text = String(raw ?? '').trim()
  if (!text) return null
  const num = Number(text)
  return Number.isFinite(num) ? num : null
}

const selectedWebProfile = computed(() =>
  data.value?.model_profiles.find((p) => p.id === (webModelId.value || data.value?.effective_models.web.profile_id)),
)

const supportedEfforts = computed(() => {
  const set = new Set<string>()
  for (const p of data.value?.model_profiles ?? []) {
    for (const e of p.supported_reasoning_efforts) set.add(e)
  }
  return Array.from(set)
})

function hydrateForm(payload: AdminConfigResponseDTO): void {
  const m = payload.config.models
  webModelId.value = m.web_model_id ?? ''
  onebotModelId.value = m.onebot_model_id ?? ''
  maxToolRounds.value = m.max_tool_rounds !== null ? String(m.max_tool_rounds) : ''
  reasoningEffort.value = m.reasoning_effort ?? ''
  calibrationMode.value =
    m.answer_calibration_enabled === true ? 'on' : m.answer_calibration_enabled === false ? 'off' : 'default'
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const res = await adminApi.getConfig()
    data.value = res
    hydrateForm(res)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

async function save(): Promise<void> {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const rounds = parseOptionalNumber(maxToolRounds.value)
    const res = await adminApi.patchConfig({
      models: {
        web_model_id: webModelId.value || null,
        onebot_model_id: onebotModelId.value || null,
        max_tool_rounds: rounds,
        reasoning_effort: reasoningEffort.value || null,
        answer_calibration_enabled:
          calibrationMode.value === 'on' ? true : calibrationMode.value === 'off' ? false : null,
      },
    })
    data.value = res
    hydrateForm(res)
    notice.value = `模型配置已保存（v${res.config.version}），下一次 Web 与 QQ 查询将自动热生效。`
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-models">
    <div class="admin-section-head">
      <div>
        <h2>模型与推理配置</h2>
        <p class="admin-subtitle">从 config/models.yaml 选择模型 Profile，支持 Web 与 QQ 机器人分别热切换，无需重启。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="loading" @click="load">
        {{ loading ? '加载中…' : '刷新目录' }}
      </button>
    </div>

    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="notice" class="admin-banner success" role="status">{{ notice }}</div>

    <div v-if="data" class="admin-two-col">
      <article class="admin-card">
        <div class="admin-card-head">
          <h3>通道模型与运行预算</h3>
          <span class="admin-pill">v{{ data.config.version }}</span>
        </div>

        <form class="admin-form" @submit.prevent="save">
          <label class="admin-field">
            <span>Web 查询主模型</span>
            <select v-model="webModelId" data-testid="admin-web-model-select">
              <option value="">跟随环境变量 / 目录默认</option>
              <option v-for="p in data.model_profiles" :key="p.id" :value="p.id">
                {{ p.id }}（{{ p.provider }} / {{ p.model }}）{{ p.ready ? '' : ' [未就绪]' }}
              </option>
            </select>
          </label>

          <label class="admin-field">
            <span>QQ 机器人默认模型</span>
            <select v-model="onebotModelId" data-testid="admin-onebot-model-select">
              <option value="">跟随 Web 查询主模型</option>
              <option v-for="p in data.model_profiles" :key="p.id" :value="p.id">
                {{ p.id }}（{{ p.provider }} / {{ p.model }}）{{ p.ready ? '' : ' [未就绪]' }}
              </option>
            </select>
            <small>可在「群聊与权限」页为单个群单独指定模型覆盖。</small>
          </label>

          <div class="admin-form-grid">
            <label class="admin-field">
              <span>最大工具调用轮数（1–12）</span>
              <input
                v-model="maxToolRounds"
                type="number"
                min="1"
                max="12"
                placeholder="默认 6"
                data-testid="admin-max-tool-rounds"
              />
            </label>

            <label class="admin-field">
              <span>推理档位（ChatGPT 订阅模型生效）</span>
              <select v-model="reasoningEffort">
                <option value="">沿用 Profile 默认</option>
                <option v-for="effort in supportedEfforts" :key="effort" :value="effort">{{ effort }}</option>
              </select>
            </label>
          </div>

          <label class="admin-field">
            <span>独立证据核验校准（Calibration）</span>
            <select v-model="calibrationMode">
              <option value="default">沿用环境变量默认（默认关闭）</option>
              <option value="on">强制开启</option>
              <option value="off">强制关闭（更低延迟与 Token 消耗）</option>
            </select>
          </label>

          <div class="admin-actions-row">
            <button type="submit" class="admin-btn primary" :disabled="saving" data-testid="admin-save-models">
              {{ saving ? '保存中…' : '保存并立即生效' }}
            </button>
          </div>
        </form>
      </article>

      <article class="admin-card">
        <div class="admin-card-head">
          <h3>当前实际生效与已登记 Profile</h3>
        </div>

        <div class="admin-effective-strip">
          <div>
            <span class="admin-kpi-label">Web 生效</span>
            <strong>{{ data.effective_models.web.model || '未就绪' }}</strong>
            <small>{{ data.effective_models.web.provider }} · 最多 {{ data.effective_models.web.max_tool_rounds ?? '—' }} 轮工具</small>
          </div>
          <div>
            <span class="admin-kpi-label">QQ 生效</span>
            <strong>{{ data.effective_models.onebot.model || '未就绪' }}</strong>
            <small>{{ data.effective_models.onebot.provider }} · 校准 {{ data.effective_models.onebot.answer_calibration_enabled ? '开' : '关' }}</small>
          </div>
        </div>

        <div class="admin-profile-list">
          <div v-for="profile in data.model_profiles" :key="profile.id" class="admin-profile-item">
            <div class="admin-profile-top">
              <strong>{{ profile.id }}</strong>
              <span class="admin-pill" :class="profile.ready ? 'accent' : 'danger'">
                {{ profile.ready ? '已就绪' : '未就绪' }}
              </span>
            </div>
            <div class="admin-profile-meta">
              {{ profile.provider }} / {{ profile.model }} · {{ profile.auth_type === 'chatgpt_oauth' ? 'ChatGPT OAuth' : `API Key (${profile.auth_env})` }}
            </div>
            <div v-if="!profile.ready && profile.message" class="admin-profile-err">{{ profile.message }}</div>
          </div>
        </div>
        <p v-if="selectedWebProfile && !selectedWebProfile.ready" class="admin-hint is-danger">
          提示：当前选中的 Web 模型「{{ selectedWebProfile.id }}」尚未完成授权或缺少密钥。
        </p>
      </article>
    </div>
  </section>
</template>
