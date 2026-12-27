<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { adminApi } from '@/api/admin'
import { errorMessage } from '@/api/http'
import { formatEffectiveModel } from '@/utils/format'
import AdminChatGPTAccountsCard from './AdminChatGPTAccountsCard.vue'
import AdminModelEditor from './AdminModelEditor.vue'
import type { AdminConfigResponseDTO, ModelProfileInput, ModelProfileStatusDTO } from '@/types/admin'

const emit = defineEmits<{ selected: [config: AdminConfigResponseDTO] }>()

const data = ref<AdminConfigResponseDTO | null>(null)
const formRevision = ref<string | null>(null)
const chatgptCard = ref<InstanceType<typeof AdminChatGPTAccountsCard> | null>(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const web = ref('')
const qq = ref('')
const digest = ref('')
const rounds = ref<number | ''>('')
const chatgptEffort = ref('')
const apiEffort = ref('')
const editorOpen = ref(false)
const editingProfile = ref<ModelProfileStatusDTO | null>(null)
const testingProfileId = ref<string | null>(null)
const syncingCapabilities = ref(false)
const confirmDeleteId = ref<string | null>(null)

const available = computed(() => data.value?.model_profiles.filter(p => p.ready) ?? [])
const selectedProfiles = computed(() =>
  (data.value?.model_profiles ?? []).filter(p => p.id === web.value || p.id === qq.value || p.id === digest.value),
)
const chatgptProfiles = computed(() => selectedProfiles.value.filter(p => p.provider === 'chatgpt-plan'))
const apiProfiles = computed(() => selectedProfiles.value.filter(p => p.provider !== 'chatgpt-plan'))
const chatgptEfforts = computed(() => [...new Set(chatgptProfiles.value.flatMap(p => p.supported_reasoning_efforts))])
const apiEfforts = computed(() => [...new Set(apiProfiles.value.flatMap(p => p.supported_reasoning_efforts))])
const defaultChatgptEffort = computed(() => {
  const defaults = [...new Set(chatgptProfiles.value.map(p => p.default_reasoning_effort).filter((v): v is string => !!v))]
  return defaults.length === 1 ? defaults[0]! : null
})
const defaultApiEffort = computed(() => {
  const defaults = [...new Set(apiProfiles.value.map(p => p.default_reasoning_effort).filter((v): v is string => !!v))]
  return defaults.length === 1 ? defaults[0]! : null
})
const defaultToolRounds = computed(() => data.value?.service_defaults?.max_tool_rounds ?? 6)
const webDisplayName = computed(() => {
  const matched = available.value.find(p => p.id === web.value)
  if (matched) return matched.id !== matched.model ? `${matched.id} · ${matched.model}` : matched.model
  const eff = data.value?.effective_models.web
  if (eff?.profile_id && eff.model && eff.profile_id !== eff.model) return `${eff.profile_id} · ${eff.model}`
  return eff?.model ?? eff?.profile_id ?? '未选择'
})

function effectiveSummary(channel: 'web' | 'onebot' | 'digest'): string {
  return formatEffectiveModel(data.value?.effective_models[channel], {
    includeEffort: true,
    includeError: true,
    unconfiguredText: '未配置',
  })
}

function formatContextWindow(tokens?: number | null): string | null {
  if (!tokens || tokens <= 0) return null
  if (tokens >= 1_000_000 && tokens % 1_000_000 === 0) return `${tokens / 1_000_000}M`
  if (tokens >= 1_000) return `${Math.round(tokens / 1_000)}k`
  return String(tokens)
}

function profileEndpointHost(p: ModelProfileStatusDTO): string | null {
  if (p.auth_type !== 'api_key' || !p.base_url) return null
  try {
    return new URL(p.base_url).host
  } catch {
    return null
  }
}

watch(apiEfforts, list => {
  if (!list.length || (apiEffort.value && !list.includes(apiEffort.value))) {
    apiEffort.value = ''
  }
})

watch(chatgptEfforts, list => {
  if (!list.length || (chatgptEffort.value && !list.includes(chatgptEffort.value))) {
    chatgptEffort.value = ''
  }
})

function hydrate(res: AdminConfigResponseDTO): void {
  data.value = res
  formRevision.value = res.catalog_revision
  const m = res.config.models
  const current = m.web_model_id ?? res.effective_models.web.profile_id
  web.value = available.value.find(p => p.id === current)?.id ?? ''
  qq.value = m.onebot_model_id ?? ''
  digest.value = m.digest_model_id ?? ''
  rounds.value = m.max_tool_rounds ?? ''
  chatgptEffort.value = m.reasoning_effort ?? ''
  apiEffort.value = m.api_reasoning_effort ?? ''
  if (!res.catalog_revision) error.value = res.effective_models.web.error ?? '无法读取模型配置文件'
}

async function run(action: () => Promise<void>): Promise<void> {
  if (busy.value) return
  busy.value = true
  notice.value = error.value = ''
  try {
    await action()
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = false
  }
}

function load(): void {
  void run(async () => hydrate(await adminApi.getConfig()))
  void chatgptCard.value?.load()
}

async function refreshModelConfigQuietly(): Promise<void> {
  try {
    // 账号切号或登录后只刷新目录就绪态与生效摘要，保留用户尚未保存的模型表单草稿。
    data.value = await adminApi.getConfig()
  } catch {
    // 保持当前页面内容，等待用户手动刷新
  }
}

function save(): void {
  const revision = formRevision.value
  if (!revision || !web.value) return
  void run(async () => {
    const existing = data.value?.config.models
    const resolvedChatgptEffort = chatgptEfforts.value.length
      ? (chatgptEffort.value && chatgptEfforts.value.includes(chatgptEffort.value) ? chatgptEffort.value : null)
      : (existing?.reasoning_effort ?? null)
    const resolvedApiEffort = apiEfforts.value.length
      ? (apiEffort.value && apiEfforts.value.includes(apiEffort.value) ? apiEffort.value : null)
      : (existing?.api_reasoning_effort ?? null)
    hydrate(await adminApi.patchConfig({
      revision,
      models: {
        web_model_id: web.value,
        onebot_model_id: qq.value || null,
        digest_model_id: digest.value || null,
        max_tool_rounds: rounds.value === '' ? null : rounds.value,
        reasoning_effort: resolvedChatgptEffort,
        api_reasoning_effort: resolvedApiEffort,
      },
    }))
    if (data.value) emit('selected', data.value)
    notice.value = '已写入模型配置文件，下次提问及日报运行生效。'
  })
}

function openEditor(profile?: ModelProfileStatusDTO): void {
  notice.value = error.value = ''
  editingProfile.value = profile ?? null
  editorOpen.value = true
}

function closeEditor(): void {
  editorOpen.value = false
  editingProfile.value = null
  error.value = ''
}

function handleSaveProfile(payload: { profile: ModelProfileInput; edit: boolean }): void {
  const revision = data.value?.catalog_revision
  if (!revision) return
  void run(async () => {
    const prevRev = data.value?.catalog_revision
    const res = await adminApi.saveProfile(payload.profile, payload.edit, revision)
    const savedId = res.saved_profile_id || payload.profile.id
    data.value = res
    if (formRevision.value === prevRev) formRevision.value = res.catalog_revision
    closeEditor()
    if (!web.value && savedId && available.value.some(p => p.id === savedId)) web.value = savedId
    const active = [res.effective_models.web, res.effective_models.onebot, res.effective_models.digest]
      .some(p => p?.profile_id === savedId)
    notice.value = active ? '模型已保存，下次提问及日报使用新配置。' : `模型 ${savedId} 已保存，请在左侧模型分配中选择使用。`
  })
}

async function testProfile(p: ModelProfileStatusDTO): Promise<void> {
  if (busy.value || testingProfileId.value) return
  testingProfileId.value = p.id
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.checkWebModel(p.id)
    notice.value = `模型 ${p.id}（${res.model}）连接测试成功。`
  } catch (err) {
    error.value = `测试 ${p.id} 失败：${errorMessage(err)}`
  } finally {
    testingProfileId.value = null
  }
}

async function syncCapabilities(): Promise<void> {
  const revision = formRevision.value ?? data.value?.catalog_revision
  if (!revision || busy.value || syncingCapabilities.value || editorOpen.value) return
  syncingCapabilities.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.syncModelCapabilities(revision)
    data.value = res
    if (formRevision.value === revision) formRevision.value = res.catalog_revision
    const syncedCount = res.sync.synced.length
    const skippedCount = res.sync.skipped.length
    if (!syncedCount) {
      notice.value = skippedCount ? '未能从服务商拉取到可更新的模型思考强度。' : '当前没有需要同步思考强度的模型。'
    } else if (res.sync.changed) {
      notice.value = skippedCount
        ? `已同步 ${syncedCount} 个模型的思考强度（${skippedCount} 个未返回目录）。`
        : `已同步 ${syncedCount} 个模型的思考强度。`
    } else {
      notice.value = `已核对 ${syncedCount} 个模型，思考强度已是最新。`
    }
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    syncingCapabilities.value = false
  }
}

function deleteProfile(p: ModelProfileStatusDTO): void {
  const revision = data.value?.catalog_revision
  if (!revision || busy.value) return
  confirmDeleteId.value = null
  void run(async () => {
    const prevRev = data.value?.catalog_revision
    const res = await adminApi.deleteProfile(p.id, revision)
    data.value = res
    if (formRevision.value === prevRev) formRevision.value = res.catalog_revision
    notice.value = `已删除模型配置 ${p.id}。`
  })
}

onMounted(load)
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-models">
    <div class="admin-section-head">
      <div>
        <h2>模型配置</h2>
        <p class="admin-subtitle">网页对话、QQ 机器人和每日日报可以分别指定模型，并在此直接切换 ChatGPT 订阅账号。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="busy || editorOpen" @click="load">重新读取</button>
    </div>
    <div v-if="error && !editorOpen" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="notice" class="admin-banner success" role="status">{{ notice }}</div>
    <p v-if="busy && !data" class="admin-muted">正在读取模型配置…</p>

    <div v-if="data" class="admin-two-col">
      <article class="admin-card">
        <div class="admin-card-head">
          <h3>模型分配与参数</h3>
        </div>
        <dl class="admin-effective-summary" data-testid="admin-effective-summary">
          <div>
            <dt>当前网页对话</dt>
            <dd>{{ effectiveSummary('web') }}</dd>
          </div>
          <div>
            <dt>当前 QQ 机器人</dt>
            <dd>{{ effectiveSummary('onebot') }}</dd>
          </div>
          <div v-if="data.effective_models.digest">
            <dt>当前每日日报</dt>
            <dd>{{ effectiveSummary('digest') }}</dd>
          </div>
        </dl>
        <form @submit.prevent="save">
          <fieldset class="admin-form" :disabled="busy || editorOpen || !data.catalog_revision">
            <label class="admin-field">
              <span>网页对话</span>
              <select v-model="web" required data-testid="admin-web-model-select">
                <option disabled value="">请选择模型</option>
                <option v-if="web && !available.some(p => p.id === web)" disabled :value="web">所选模型当前不可用，请重新选择</option>
                <option v-for="p in available" :key="p.id" :value="p.id">{{ p.id }}{{ p.id !== p.model ? ' · ' + p.model : '' }}</option>
              </select>
            </label>
            <label class="admin-field">
              <span>QQ 机器人</span>
              <select v-model="qq" data-testid="admin-onebot-model-select">
                <option value="">跟随网页（当前：{{ webDisplayName }}）</option>
                <option v-if="qq && !available.some(p => p.id === qq)" disabled :value="qq">原模型不可用，请重新选择</option>
                <option v-for="p in available" :key="p.id" :value="p.id">{{ p.id }}{{ p.id !== p.model ? ' · ' + p.model : '' }}</option>
              </select>
              <small>可以在「群聊与权限」中给单个群指定模型。</small>
            </label>
            <label class="admin-field">
              <span>每日日报</span>
              <select v-model="digest" data-testid="admin-digest-model-select">
                <option value="">跟随网页（当前：{{ webDisplayName }}）</option>
                <option v-if="digest && !available.some(p => p.id === digest)" disabled :value="digest">原模型不可用，请重新选择</option>
                <option v-for="p in available" :key="p.id" :value="p.id">{{ p.id }}{{ p.id !== p.model ? ' · ' + p.model : '' }}</option>
              </select>
              <small>用于云端每晚定时日报及未显式指定 --model 的日报命令。</small>
            </label>
            <p v-if="!available.length" class="admin-hint is-danger">还没有已配置凭据的模型，请先添加模型或补充密钥。</p>
            <p v-else-if="!data.effective_models.web.profile_id && data.effective_models.web.model" class="admin-hint">
              当前使用升级前的模型 {{ data.effective_models.web.model }}，保存设置后使用此处选择的模型。
            </p>
            <p v-else-if="!web || !available.some(p => p.id === web)" class="admin-hint is-danger">所选网页模型当前不可用或不在可选目录，请重新选择或恢复账号授权。</p>
            <label class="admin-field">
              <span>每次提问最多调用工具的轮数</span>
              <input v-model="rounds" type="number" min="1" max="12" :placeholder="`当前默认 ${defaultToolRounds} 轮`" data-testid="admin-max-tool-rounds" />
            </label>
            <label v-if="apiEfforts.length" class="admin-field">
              <span>{{ chatgptEfforts.length ? 'API 模型思考强度' : '思考强度' }}</span>
              <select v-model="apiEffort" data-testid="admin-api-reasoning-effort">
                <option value="">{{ defaultApiEffort ? `跟随模型默认（${defaultApiEffort}）` : '跟随模型默认' }}</option>
                <option v-for="option in apiEfforts" :key="option" :value="option">{{ option }}</option>
              </select>
            </label>
            <label v-if="chatgptEfforts.length" class="admin-field">
              <span>{{ apiEfforts.length ? 'ChatGPT 订阅思考强度' : '思考强度' }}</span>
              <select v-model="chatgptEffort" data-testid="admin-chatgpt-reasoning-effort">
                <option value="">{{ defaultChatgptEffort ? `跟随模型默认（${defaultChatgptEffort}）` : '跟随模型默认' }}</option>
                <option v-for="option in chatgptEfforts" :key="option" :value="option">{{ option }}</option>
              </select>
            </label>
            <div class="admin-actions-row">
              <button
                type="submit"
                class="admin-btn primary"
                data-testid="admin-save-models"
                :disabled="!web || !available.some(p => p.id === web) || (!!qq && !available.some(p => p.id === qq)) || (!!digest && !available.some(p => p.id === digest))"
              >
                保存模型设置
              </button>
            </div>
          </fieldset>
        </form>
      </article>

      <div class="admin-col-stack">
        <article class="admin-card">
          <div class="admin-card-head">
            <h3>{{ editorOpen ? (editingProfile ? '编辑模型' : '添加模型') : '我的模型' }}</h3>
            <div v-if="!editorOpen" class="admin-actions-row">
              <button
                type="button"
                class="admin-btn secondary small"
                data-testid="admin-sync-capabilities"
                :disabled="busy || syncingCapabilities || !data.catalog_revision"
                @click="syncCapabilities"
              >
                {{ syncingCapabilities ? '同步中…' : '同步思考强度' }}
              </button>
              <button
                type="button"
                class="admin-btn secondary small"
                data-testid="admin-add-model"
                :disabled="busy || syncingCapabilities || !data.catalog_revision"
                @click="openEditor()"
              >
                ＋ 添加模型
              </button>
            </div>
          </div>

          <AdminModelEditor
            v-if="editorOpen"
            :initial-profile="editingProfile"
            :profiles="data.model_profiles"
            :saving="busy"
            :save-error="error"
            @save="handleSaveProfile"
            @cancel="closeEditor"
            @clear-error="error = ''"
          />

          <template v-else>
            <div v-for="p in data.model_profiles" :key="p.id" class="admin-profile-item">
              <div class="admin-profile-top">
                <strong>{{ p.id }}</strong>
                <div class="admin-actions-row">
                  <button
                    type="button"
                    class="admin-btn secondary small"
                    :disabled="busy || !p.ready || testingProfileId !== null"
                    :data-testid="`admin-test-profile-${p.id}`"
                    @click="testProfile(p)"
                  >
                    {{ testingProfileId === p.id ? '测试中…' : '测试' }}
                  </button>
                  <button type="button" class="admin-btn secondary small" :disabled="busy" @click="openEditor(p)">编辑</button>
                  <button
                    v-if="confirmDeleteId !== p.id"
                    type="button"
                    class="admin-btn ghost small"
                    :disabled="busy"
                    :data-testid="`admin-delete-profile-${p.id}`"
                    @click="confirmDeleteId = p.id"
                  >
                    删除
                  </button>
                  <template v-else>
                    <button
                      type="button"
                      class="admin-btn danger-outline small"
                      :disabled="busy"
                      :data-testid="`admin-confirm-delete-profile-${p.id}`"
                      @click="deleteProfile(p)"
                    >
                      确认删除
                    </button>
                    <button type="button" class="admin-btn ghost small" @click="confirmDeleteId = null">取消</button>
                  </template>
                </div>
              </div>
              <div class="admin-profile-meta">
                {{ p.provider }} · {{ p.model }}<template v-if="profileEndpointHost(p)"> · {{ profileEndpointHost(p) }}</template><template v-if="formatContextWindow(p.effective_context_window_tokens)"> · {{ formatContextWindow(p.effective_context_window_tokens) }}</template>
              </div>
              <div
                v-if="p.supported_reasoning_efforts.length"
                class="admin-profile-efforts"
                :data-testid="`admin-profile-efforts-${p.id}`"
              >
                思考强度：{{ p.supported_reasoning_efforts.map(item => p.default_reasoning_effort === item ? `${item}（默认）` : item).join(' · ') }}
              </div>
              <div class="admin-actions-row">
                <span class="admin-pill" :class="p.ready ? 'accent' : 'danger'">
                  {{ p.ready ? '可用' : (p.error_code === 'CHATGPT_BRIDGE_OFFLINE' ? '桥接离线' : '缺少有效凭据') }}
                </span>
                <span v-if="data.effective_models.web.profile_id === p.id" class="admin-pill">网页</span>
                <span v-if="data.effective_models.onebot.profile_id === p.id" class="admin-pill">QQ</span>
                <span v-if="data.effective_models.digest?.profile_id === p.id" class="admin-pill">日报</span>
              </div>
              <p v-if="!p.ready" class="admin-profile-err">
                {{ p.error_code === 'CHATGPT_BRIDGE_OFFLINE'
                  ? (p.message || '本机 ChatGPT 桥接离线，请唤醒 Mac 或切换其他模型。')
                  : (p.auth_type === 'api_key' ? '请编辑模型，填写 API Key。' : '请在下方「ChatGPT 订阅账号」完成登录或切号。') }}
              </p>
            </div>
            <p class="admin-hint">仅已配置凭据的模型可供选择。实际可用性取决于服务商授权和额度。</p>
          </template>
        </article>

        <AdminChatGPTAccountsCard ref="chatgptCard" @catalog-changed="refreshModelConfigQuietly" />
      </div>
    </div>
  </section>
</template>
