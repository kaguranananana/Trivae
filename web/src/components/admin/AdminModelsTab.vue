<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { adminApi } from '@/api/admin'
import type {
  AdminConfigResponseDTO,
  ChatGPTAccountDTO,
  ChatGPTAccountsStatusDTO,
  ModelCapabilitiesDTO,
  ModelProfileInput,
  ModelProfileStatusDTO,
} from '@/types/admin'

const emit = defineEmits<{ selected: [config: AdminConfigResponseDTO] }>()
const data = ref<AdminConfigResponseDTO | null>(null)
const formRevision = ref<string | null>(null)
const chatgpt = ref<ChatGPTAccountsStatusDTO | null>(null)
const chatgptBusy = ref(false)
const chatgptError = ref('')
const chatgptNotice = ref('')
const busy = ref(false)
const error = ref('')
const notice = ref('')
const web = ref('')
const qq = ref('')
const digest = ref('')
const rounds = ref<number | ''>('')
const chatgptEffort = ref('')
const apiEffort = ref('')
const calibration = ref<boolean>(false)
const calibrationTouched = ref(false)
const editor = ref<ModelProfileInput | null>(null)
const editing = ref(false)
const testingProfileId = ref<string | null>(null)
const testingDraft = ref(false)
const draftNotice = ref('')
const discoveringModels = ref(false)
const syncingCapabilities = ref(false)
const discoveredModels = ref<string[]>([])
const discoveredCapabilities = ref<Record<string, ModelCapabilitiesDTO>>({})
const discoveredTotal = ref(0)
const discoverError = ref('')
const modelFilter = ref('')
const confirmDeleteId = ref<string | null>(null)

let loginPollTimer: number | null = null
let awaitingLoginCompletion = false
let discoverRequestSeq = 0
let draftCheckRequestSeq = 0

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
const defaultCalibration = computed(() => data.value?.service_defaults?.answer_calibration_enabled ?? false)
const webDisplayName = computed(() => {
  const matched = available.value.find(p => p.id === web.value)
  if (matched) return matched.id !== matched.model ? `${matched.id} · ${matched.model}` : matched.model
  const eff = data.value?.effective_models.web
  if (eff?.profile_id && eff.model && eff.profile_id !== eff.model) return `${eff.profile_id} · ${eff.model}`
  return eff?.model ?? eff?.profile_id ?? '未选择'
})

const chatgptStatusBadge = computed(() => {
  const state = chatgpt.value
  if (!state) return { label: '未检测', tone: '' }
  if (state.mode === 'bridge' && state.bridge_online === false) {
    return { label: 'Mac 桥接离线', tone: 'danger' }
  }
  const prefix = state.mode === 'bridge' ? 'Mac 桥接' : '本机'
  if (state.authenticated && state.plan_usage_enabled) {
    return { label: `${prefix} · 已授权`, tone: 'accent' }
  }
  if (state.authenticated) {
    return { label: `${prefix} · 缺少订阅权限`, tone: 'danger' }
  }
  return { label: `${prefix} · 未登录`, tone: 'danger' }
})

const chatgptActionsDisabled = computed(() => {
  const state = chatgpt.value
  return chatgptBusy.value || !state || state.login_in_progress || (state.mode === 'bridge' && state.bridge_online === false)
})

function effectiveSummary(channel: 'web' | 'onebot' | 'digest'): string {
  const eff = data.value?.effective_models[channel]
  if (!eff || eff.status !== 'ready') return eff?.error ? `不可用（${eff.error}）` : '未配置'
  const baseName = eff.profile_id && eff.model && eff.profile_id !== eff.model
    ? `${eff.profile_id} (${eff.model})`
    : (eff.model ?? eff.profile_id ?? '未配置')
  return eff.reasoning_effort ? `${baseName} · ${eff.reasoning_effort}` : baseName
}

function isActiveAccount(account: ChatGPTAccountDTO): boolean {
  const active = chatgpt.value?.active_account || chatgpt.value?.selected_account
  return !!active && account.account_id === active
}

function shortAccountId(accountId: string): string {
  if (accountId.length <= 18) return accountId
  return `${accountId.slice(0, 8)}…${accountId.slice(-6)}`
}

function stopLoginPolling() {
  if (loginPollTimer !== null) {
    window.clearInterval(loginPollTimer)
    loginPollTimer = null
  }
}

function startLoginPolling() {
  if (loginPollTimer !== null) return
  loginPollTimer = window.setInterval(() => {
    void pollChatGPTAccounts()
  }, 2000)
}

function applyChatGPTState(state: ChatGPTAccountsStatusDTO | null) {
  chatgpt.value = state
  if (!state) {
    stopLoginPolling()
    awaitingLoginCompletion = false
    return
  }
  const hasTransportError = Boolean(state.error) || (state.mode === 'bridge' && state.bridge_online === false)
  if (hasTransportError) {
    stopLoginPolling()
    awaitingLoginCompletion = false
    chatgptNotice.value = ''
    chatgptError.value = state.error || '本机 ChatGPT 桥接离线，无法确认授权状态。'
    return
  }
  if (state.login_in_progress) {
    awaitingLoginCompletion = true
    startLoginPolling()
    return
  }
  stopLoginPolling()
  if (awaitingLoginCompletion) {
    awaitingLoginCompletion = false
    if (state.last_login_error) {
      chatgptError.value = `授权未完成：${state.last_login_error}`
      chatgptNotice.value = ''
    } else if (state.last_login_account_id) {
      chatgptError.value = ''
      chatgptNotice.value = 'ChatGPT 账号登录完成，已立即生效。'
      void refreshModelConfigQuietly()
    } else {
      chatgptNotice.value = ''
      void refreshModelConfigQuietly()
    }
  }
}

async function pollChatGPTAccounts() {
  try {
    const res = await adminApi.chatgptAccounts()
    applyChatGPTState(res)
  } catch (err) {
    awaitingLoginCompletion = false
    chatgptNotice.value = ''
    chatgptError.value = err instanceof Error ? err.message : String(err)
    stopLoginPolling()
  }
}

function refreshCatalogState(res: AdminConfigResponseDTO) {
  // 账号切号或登录后只刷新目录就绪态与生效摘要，保留用户尚未保存的模型表单草稿。
  data.value = res
}

async function refreshModelConfigQuietly() {
  try {
    refreshCatalogState(await adminApi.getConfig())
  } catch {
    // 保持当前页面内容，等待用户手动刷新
  }
}

async function loadChatGPTAccounts() {
  if (typeof adminApi.chatgptAccounts !== 'function') return
  chatgptBusy.value = true
  chatgptError.value = ''
  try {
    const res = await adminApi.chatgptAccounts()
    if (res) applyChatGPTState(res)
  } catch (err) {
    chatgptError.value = err instanceof Error ? err.message : String(err)
  } finally {
    chatgptBusy.value = false
  }
}

async function selectChatGPTAccount(account: ChatGPTAccountDTO) {
  if (chatgptActionsDisabled.value) return
  chatgptBusy.value = true
  chatgptError.value = ''
  chatgptNotice.value = ''
  try {
    const res = await adminApi.selectChatGPTAccount(account.account_id)
    applyChatGPTState(res)
    await refreshModelConfigQuietly()
    chatgptNotice.value = `已切换至 ${account.email || shortAccountId(account.account_id)}，下次提问立即生效。`
  } catch (err) {
    chatgptError.value = err instanceof Error ? err.message : String(err)
  } finally {
    chatgptBusy.value = false
  }
}

async function startChatGPTLogin(options: { new_account?: boolean; account_id?: string }) {
  if (chatgptActionsDisabled.value) return
  chatgptBusy.value = true
  chatgptError.value = ''
  chatgptNotice.value = ''
  try {
    const res = await adminApi.loginChatGPTAccount(options)
    awaitingLoginCompletion = true
    applyChatGPTState(res)
    if (res.login_in_progress) {
      chatgptNotice.value = res.mode === 'bridge'
        ? '已在 Mac 系统浏览器打开授权页，完成登录后将自动刷新并生效。'
        : '已在系统浏览器打开授权页，完成登录后将自动刷新并生效。'
    }
  } catch (err) {
    chatgptError.value = err instanceof Error ? err.message : String(err)
  } finally {
    chatgptBusy.value = false
  }
}

async function logoutChatGPTAccount(account: ChatGPTAccountDTO) {
  if (chatgptActionsDisabled.value) return
  chatgptBusy.value = true
  chatgptError.value = ''
  chatgptNotice.value = ''
  try {
    const res = await adminApi.logoutChatGPTAccount(account.account_id)
    applyChatGPTState(res)
    await refreshModelConfigQuietly()
    chatgptNotice.value = res.warning
      ? `本地令牌已清除（${res.warning}）`
      : `已退出 ${account.email || shortAccountId(account.account_id)}。`
  } catch (err) {
    chatgptError.value = err instanceof Error ? err.message : String(err)
  } finally {
    chatgptBusy.value = false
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

function hydrate(res: AdminConfigResponseDTO) {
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
  calibration.value = m.answer_calibration_enabled
    ?? res.effective_models.web.answer_calibration_enabled
    ?? res.service_defaults?.answer_calibration_enabled
    ?? false
  calibrationTouched.value = false
  if (!res.catalog_revision) error.value = res.effective_models.web.error ?? '无法读取模型配置文件'
}

async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  notice.value = error.value = ''
  try {
    await action()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = false
  }
}

function load() {
  void run(async () => hydrate(await adminApi.getConfig()))
  void loadChatGPTAccounts()
}

function save() {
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
    const resolvedCalibration = (
      calibrationTouched.value || existing?.answer_calibration_enabled != null
        ? calibration.value
        : null
    )
    hydrate(await adminApi.patchConfig({
      revision,
      models: {
        web_model_id: web.value,
        onebot_model_id: qq.value || null,
        digest_model_id: digest.value || null,
        max_tool_rounds: rounds.value === '' ? null : rounds.value,
        reasoning_effort: resolvedChatgptEffort,
        api_reasoning_effort: resolvedApiEffort,
        answer_calibration_enabled: resolvedCalibration,
      },
    }))
    if (data.value) emit('selected', data.value)
    notice.value = '已写入模型配置文件，下次提问及日报运行生效。'
  })
}

const filteredDiscoveredModels = computed(() => {
  const query = modelFilter.value.trim().toLowerCase()
  if (!query) return discoveredModels.value
  return discoveredModels.value.filter(item => item.toLowerCase().includes(query))
})

const canDiscoverModels = computed(() => {
  const form = editor.value
  if (!form || discoveringModels.value || busy.value || testingDraft.value) return false
  if (form.provider === 'chatgpt-plan') return true
  return Boolean(form.base_url.trim()) && Boolean(form.api_key.trim() || editing.value)
})

const canTestDraft = computed(() => {
  const form = editor.value
  if (!form || testingDraft.value || busy.value || discoveringModels.value) return false
  if (!form.model.trim()) return false
  if (form.provider === 'chatgpt-plan') return true
  return Boolean(form.base_url.trim()) && Boolean(form.api_key.trim() || editing.value)
})

const contextWindowPlaceholder = computed(() => {
  const form = editor.value
  if (!form) return '留空自动识别，如 200000'
  const modelId = form.model.trim()
  const detected = discoveredCapabilities.value[modelId]?.context_window_tokens
  if (detected) return `自动识别：${detected}（留空沿用）`
  if (editing.value) {
    const saved = data.value?.model_profiles.find(p => p.id === form.id && p.model === modelId)
    if (saved?.discovered_context_window_tokens) {
      return `自动识别：${saved.discovered_context_window_tokens}（留空沿用）`
    }
  }
  return '留空自动识别，如 200000'
})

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

function editorDiscoverSignature(form: ModelProfileInput | null): string {
  if (!form) return ''
  return JSON.stringify([
    form.provider,
    form.provider === 'chatgpt-plan' ? '' : form.base_url.trim(),
    form.provider === 'chatgpt-plan' ? '' : form.api_key.trim(),
    editing.value ? form.id : '',
  ])
}

function editorDraftSignature(form: ModelProfileInput | null): string {
  if (!form) return ''
  return JSON.stringify([editorDiscoverSignature(form), form.model.trim()])
}

watch(
  () => editorDiscoverSignature(editor.value),
  (next, prev) => {
    if (next === prev) return
    discoverRequestSeq += 1
    draftCheckRequestSeq += 1
    discoveringModels.value = false
    testingDraft.value = false
    discoveredModels.value = []
    discoveredCapabilities.value = {}
    discoveredTotal.value = 0
    discoverError.value = ''
    draftNotice.value = ''
    modelFilter.value = ''
    if (editor.value) error.value = ''
  },
)

watch(
  () => editor.value?.model.trim() ?? '',
  (next, prev) => {
    if (next === prev) return
    draftCheckRequestSeq += 1
    testingDraft.value = false
    draftNotice.value = ''
    if (editor.value) error.value = ''
  },
)

function resetEditorHelpers() {
  discoverRequestSeq += 1
  draftCheckRequestSeq += 1
  discoveringModels.value = false
  testingDraft.value = false
  discoveredModels.value = []
  discoveredTotal.value = 0
  discoverError.value = ''
  draftNotice.value = ''
  modelFilter.value = ''
}

function openEditor(p?: ModelProfileStatusDTO) {
  notice.value = error.value = ''
  resetEditorHelpers()
  editing.value = !!p
  editor.value = {
    id: p?.id ?? '', provider: p?.provider ?? 'openai-compatible', model: p?.model ?? '',
    base_url: p?.auth_type === 'api_key' ? p.base_url : '', api_key: '',
    model_context_window_tokens: p?.model_context_window_tokens ? String(p.model_context_window_tokens) : '',
  }
}

function closeEditor() {
  editor.value = null
  error.value = ''
  resetEditorHelpers()
}

function changeProvider() {
  const form = editor.value!
  form.api_key = ''
  form.base_url = form.provider === 'deepseek' ? 'https://api.deepseek.com' : ''
  resetEditorHelpers()
}

async function fetchProviderModels() {
  const form = editor.value
  if (!form || !canDiscoverModels.value) return
  const reqSeq = ++discoverRequestSeq
  const expectedSig = editorDiscoverSignature(form)
  discoveringModels.value = true
  discoverError.value = ''
  draftNotice.value = ''
  error.value = ''
  try {
    const res = await adminApi.discoverModels({
      provider: form.provider,
      base_url: form.provider === 'chatgpt-plan' ? undefined : form.base_url.trim(),
      api_key: form.provider === 'chatgpt-plan' ? undefined : form.api_key.trim(),
      profile_id: editing.value && form.id ? form.id : undefined,
    })
    if (reqSeq !== discoverRequestSeq || editorDiscoverSignature(editor.value) !== expectedSig) return
    discoveredModels.value = res.models
    discoveredCapabilities.value = res.model_capabilities ?? {}
    discoveredTotal.value = res.total
    modelFilter.value = ''
    if (!res.models.length) {
      discoverError.value = '接口未返回可用模型，请直接手动输入模型 ID。'
    } else if (!editor.value!.model.trim() && res.models.length === 1) {
      editor.value!.model = res.models[0]!
    }
  } catch (err) {
    if (reqSeq !== discoverRequestSeq || editorDiscoverSignature(editor.value) !== expectedSig) return
    discoveredModels.value = []
    discoveredCapabilities.value = {}
    discoveredTotal.value = 0
    discoverError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (reqSeq === discoverRequestSeq) discoveringModels.value = false
  }
}

function pickDiscoveredModel(modelId: string) {
  if (!editor.value) return
  editor.value.model = modelId
  draftNotice.value = ''
  error.value = ''
}

async function testDraftProfile() {
  const form = editor.value
  if (!form || !canTestDraft.value) return
  const reqSeq = ++draftCheckRequestSeq
  const expectedSig = editorDraftSignature(form)
  testingDraft.value = true
  error.value = ''
  draftNotice.value = ''
  try {
    const res = await adminApi.checkWebModel({
      draft: {
        id: editing.value ? form.id : '',
        provider: form.provider,
        model: form.model.trim(),
        base_url: form.provider === 'chatgpt-plan' ? '' : form.base_url.trim(),
        api_key: form.provider === 'chatgpt-plan' ? '' : form.api_key.trim(),
      },
    })
    if (reqSeq !== draftCheckRequestSeq || editorDraftSignature(editor.value) !== expectedSig) return
    draftNotice.value = `连接测试成功（${res.model}）。`
  } catch (err) {
    if (reqSeq !== draftCheckRequestSeq || editorDraftSignature(editor.value) !== expectedSig) return
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (reqSeq === draftCheckRequestSeq) testingDraft.value = false
  }
}

function saveProfile() {
  const profile = editor.value
  const revision = data.value?.catalog_revision
  if (!profile || !revision) return
  const rawCtx = String(profile.model_context_window_tokens ?? '').trim()
  const payload: ModelProfileInput = {
    id: profile.id, provider: profile.provider, model: profile.model,
    base_url: profile.base_url, api_key: profile.api_key,
    ...(rawCtx || editing.value ? { model_context_window_tokens: rawCtx } : {}),
  }
  void run(async () => {
    const prevRev = data.value?.catalog_revision
    const res = await adminApi.saveProfile(payload, editing.value, revision)
    const savedId = res.saved_profile_id || profile.id
    data.value = res
    if (formRevision.value === prevRev) formRevision.value = res.catalog_revision
    closeEditor()
    if (!web.value && savedId && available.value.some(p => p.id === savedId)) web.value = savedId
    const active = [res.effective_models.web, res.effective_models.onebot, res.effective_models.digest]
      .some(p => p?.profile_id === savedId)
    notice.value = active ? '模型已保存，下次提问及日报使用新配置。' : `模型 ${savedId} 已保存，请在左侧模型分配中选择使用。`
  })
}

async function testProfile(p: ModelProfileStatusDTO) {
  if (busy.value || testingProfileId.value) return
  testingProfileId.value = p.id
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.checkWebModel(p.id)
    notice.value = `模型 ${p.id}（${res.model}）连接测试成功。`
  } catch (err) {
    error.value = `测试 ${p.id} 失败：${err instanceof Error ? err.message : String(err)}`
  } finally {
    testingProfileId.value = null
  }
}

async function syncCapabilities() {
  const revision = formRevision.value ?? data.value?.catalog_revision
  if (!revision || busy.value || syncingCapabilities.value || editor.value) return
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
      notice.value = skippedCount
        ? '未能从服务商拉取到可更新的模型思考强度。'
        : '当前没有需要同步思考强度的模型。'
    } else if (res.sync.changed) {
      notice.value = skippedCount
        ? `已同步 ${syncedCount} 个模型的思考强度（${skippedCount} 个未返回目录）。`
        : `已同步 ${syncedCount} 个模型的思考强度。`
    } else {
      notice.value = `已核对 ${syncedCount} 个模型，思考强度已是最新。`
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    syncingCapabilities.value = false
  }
}

function deleteProfile(p: ModelProfileStatusDTO) {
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
onUnmounted(stopLoginPolling)
</script>

<template>
  <section class="admin-section" data-testid="admin-tab-models">
    <div class="admin-section-head">
      <div>
        <h2>模型配置</h2>
        <p class="admin-subtitle">网页对话、QQ 机器人和每日日报可以分别指定模型，并在此直接切换 ChatGPT 订阅账号。</p>
      </div>
      <button type="button" class="admin-btn secondary" :disabled="busy || !!editor" @click="load">重新读取</button>
    </div>
    <div v-if="error && !editor" class="admin-banner error" role="alert">{{ error }}</div>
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
          <div>
            <dt>引用复核</dt>
            <dd>{{ data.effective_models.web.answer_calibration_enabled ? '已开启' : '已关闭' }}</dd>
          </div>
        </dl>
        <form @submit.prevent="save">
          <fieldset class="admin-form" :disabled="busy || !!editor || !data.catalog_revision">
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
                <option v-for="option in apiEfforts" :key="option" :value="option">
                  {{ option }}
                </option>
              </select>
            </label>
            <label v-if="chatgptEfforts.length" class="admin-field">
              <span>{{ apiEfforts.length ? 'ChatGPT 订阅思考强度' : '思考强度' }}</span>
              <select v-model="chatgptEffort" data-testid="admin-chatgpt-reasoning-effort">
                <option value="">{{ defaultChatgptEffort ? `跟随模型默认（${defaultChatgptEffort}）` : '跟随模型默认' }}</option>
                <option v-for="option in chatgptEfforts" :key="option" :value="option">
                  {{ option }}
                </option>
              </select>
            </label>
            <label class="admin-field">
              <span>回答后再次核验引用</span>
              <select v-model="calibration" data-testid="admin-calibration-select" @change="calibrationTouched = true">
                <option :value="false">关闭{{ !defaultCalibration ? '（默认）' : '' }}</option>
                <option :value="true">开启，会增加等待时间和用量{{ defaultCalibration ? '（默认）' : '' }}</option>
              </select>
            </label>
            <div class="admin-actions-row">
              <button
                type="submit" class="admin-btn primary" data-testid="admin-save-models"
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
            <h3>{{ editor ? (editing ? '编辑模型' : '添加模型') : '我的模型' }}</h3>
            <div v-if="!editor" class="admin-actions-row">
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
                type="button" class="admin-btn secondary small" data-testid="admin-add-model"
                :disabled="busy || syncingCapabilities || !data.catalog_revision" @click="openEditor()"
              >
                ＋ 添加模型
              </button>
            </div>
          </div>
        <form v-if="editor" @submit.prevent="saveProfile">
          <fieldset class="admin-form" :disabled="busy || testingDraft">
            <label class="admin-field">
              <span>服务类型</span>
              <select v-model="editor.provider" :disabled="editing" @change="changeProvider">
                <option value="openai-compatible">OpenAI 兼容接口</option>
                <option value="deepseek">DeepSeek</option>
                <option value="chatgpt-plan">ChatGPT 订阅</option>
              </select>
            </label>
            <template v-if="editor.provider !== 'chatgpt-plan'">
              <label class="admin-field">
                <span>接口地址</span>
                <input v-model.trim="editor.base_url" type="url" required placeholder="https://api.example.com/v1" />
              </label>
              <label class="admin-field">
                <span>API Key</span>
                <input
                  v-model="editor.api_key" type="password" :required="!editing" autocomplete="new-password"
                  :placeholder="editing ? '留空保留原密钥，改地址时重填' : 'sk-...'"
                />
              </label>
            </template>
            <div class="admin-field">
              <div class="admin-field-label-row">
                <label for="admin-editor-model-id">模型 ID</label>
                <button
                  type="button"
                  class="admin-btn secondary small"
                  data-testid="admin-fetch-models"
                  :disabled="!canDiscoverModels"
                  @click="fetchProviderModels"
                >
                  {{ discoveringModels ? '获取中…' : '获取模型' }}
                </button>
              </div>
              <input
                id="admin-editor-model-id"
                v-model.trim="editor.model"
                required
                maxlength="200"
                placeholder="手动输入或点击右侧获取模型"
              />
              <p v-if="discoverError" class="admin-profile-err">{{ discoverError }}</p>
              <div v-if="discoveredModels.length" class="admin-discovered-box" data-testid="admin-discovered-models">
                <div class="admin-discovered-head">
                  <span>可用模型（{{ discoveredTotal > discoveredModels.length ? `${discoveredModels.length}/${discoveredTotal}` : discoveredModels.length }}）</span>
                  <input
                    v-if="discoveredModels.length > 8"
                    v-model.trim="modelFilter"
                    type="search"
                    class="admin-discovered-filter"
                    placeholder="筛选模型…"
                    aria-label="筛选模型"
                  />
                </div>
                <div class="admin-discovered-list">
                  <button
                    v-for="modelId in filteredDiscoveredModels"
                    :key="modelId"
                    type="button"
                    class="admin-discovered-item"
                    :class="{ 'is-selected': editor.model === modelId }"
                    :data-testid="`admin-discovered-model-${modelId}`"
                    @click="pickDiscoveredModel(modelId)"
                  >
                    <span>{{ modelId }}</span>
                    <small
                      v-if="discoveredCapabilities[modelId]?.supported_reasoning_efforts.length"
                      class="admin-discovered-efforts"
                    >
                      {{ discoveredCapabilities[modelId]!.supported_reasoning_efforts.length }} 档
                    </small>
                  </button>
                  <p v-if="!filteredDiscoveredModels.length" class="admin-hint">没有匹配的模型，可直接手动输入。</p>
                </div>
              </div>
            </div>
            <label class="admin-field">
              <span>上下文窗口（tokens，可选）</span>
              <input
                v-model.trim="editor.model_context_window_tokens"
                type="number"
                min="1"
                max="100000000"
                step="1"
                data-testid="admin-editor-context-window"
                :placeholder="contextWindowPlaceholder"
              />
            </label>
            <label class="admin-field">
              <span>配置名称</span>
              <input
                v-model.trim="editor.id"
                :disabled="editing"
                :required="editing"
                maxlength="64"
                placeholder="留空则按模型 ID 自动生成"
              />
            </label>
            <div v-if="draftNotice" class="admin-banner success" role="status" data-testid="admin-draft-check-notice">{{ draftNotice }}</div>
            <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
            <div class="admin-actions-row">
              <button class="admin-btn primary" type="submit" data-testid="admin-save-profile">{{ busy ? '正在保存…' : '保存模型' }}</button>
              <button
                type="button"
                class="admin-btn secondary"
                data-testid="admin-test-draft"
                :disabled="!canTestDraft"
                @click="testDraftProfile"
              >
                {{ testingDraft ? '测试中…' : '测试连接' }}
              </button>
              <button class="admin-btn ghost" type="button" @click="closeEditor">取消</button>
            </div>
          </fieldset>
        </form>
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

        <article v-if="chatgpt || chatgptError" class="admin-card" data-testid="admin-chatgpt-accounts-card">
          <div class="admin-card-head admin-card-head-wrap">
            <div class="admin-account-title">
              <h3>ChatGPT 订阅账号</h3>
              <span class="admin-pill" :class="chatgptStatusBadge.tone">{{ chatgptStatusBadge.label }}</span>
            </div>
            <div class="admin-actions-row">
              <button
                type="button"
                class="admin-btn primary small"
                data-testid="admin-chatgpt-login-new"
                :disabled="chatgptActionsDisabled"
                @click="startChatGPTLogin({ new_account: true })"
              >
                {{ chatgpt?.login_in_progress ? '等待浏览器授权…' : '＋ 登录新账号' }}
              </button>
              <button
                type="button"
                class="admin-btn secondary small"
                data-testid="admin-chatgpt-refresh"
                :disabled="chatgptBusy"
                @click="loadChatGPTAccounts"
              >
                刷新
              </button>
            </div>
          </div>

          <div v-if="chatgptError" class="admin-banner error" role="alert">{{ chatgptError }}</div>
          <div v-if="chatgptNotice" class="admin-banner success" role="status">{{ chatgptNotice }}</div>
          <div v-if="chatgpt?.login_in_progress" class="admin-banner" role="status" data-testid="admin-chatgpt-login-pending">
            正在等待浏览器完成 ChatGPT 登录与授权，完成后将自动切换并生效…
          </div>

          <template v-if="chatgpt">
            <p v-if="chatgpt.mode === 'bridge' && chatgpt.bridge_online === false" class="admin-hint is-danger">
              本机 ChatGPT 桥接当前离线，无法读取或切换 Mac 侧账号。请唤醒 Mac 并确认「Trivae 云端」运行后点击刷新。
            </p>
            <div v-else-if="chatgpt.accounts.length" class="admin-account-list">
              <div
                v-for="account in chatgpt.accounts"
                :key="account.account_id"
                class="admin-account-item"
                :class="{ 'is-active': isActiveAccount(account) }"
                :data-testid="`admin-chatgpt-account-${account.account_id}`"
              >
                <div class="admin-account-main">
                  <div class="admin-account-head">
                    <strong>{{ account.email || shortAccountId(account.account_id) }}</strong>
                    <span v-if="isActiveAccount(account)" class="admin-pill accent">当前使用中</span>
                    <span v-if="account.signed_in && account.plan_usage_enabled" class="admin-pill">已授权</span>
                    <span v-else-if="account.signed_in" class="admin-pill danger">缺少订阅权限</span>
                    <span v-else class="admin-pill danger">已退出</span>
                  </div>
                  <div class="admin-profile-meta" :title="account.account_id">
                    ID: {{ shortAccountId(account.account_id) }}
                  </div>
                </div>
                <div class="admin-account-actions">
                  <button
                    v-if="!isActiveAccount(account) && account.signed_in"
                    type="button"
                    class="admin-btn primary small"
                    :data-testid="`admin-chatgpt-select-${account.account_id}`"
                    :disabled="chatgptActionsDisabled"
                    @click="selectChatGPTAccount(account)"
                  >
                    切换到此账号
                  </button>
                  <button
                    v-if="!account.signed_in || !account.plan_usage_enabled"
                    type="button"
                    class="admin-btn secondary small"
                    :data-testid="`admin-chatgpt-relogin-${account.account_id}`"
                    :disabled="chatgptActionsDisabled"
                    @click="startChatGPTLogin({ new_account: false, account_id: account.account_id })"
                  >
                    重新登录
                  </button>
                  <button
                    v-if="account.signed_in"
                    type="button"
                    class="admin-btn ghost small"
                    :data-testid="`admin-chatgpt-logout-${account.account_id}`"
                    :disabled="chatgptActionsDisabled"
                    @click="logoutChatGPTAccount(account)"
                  >
                    退出
                  </button>
                </div>
              </div>
            </div>
            <p v-else class="admin-hint">
              尚未保存 ChatGPT 订阅账号。点击右上角「＋ 登录新账号」即可在系统浏览器完成授权，支持保存多个账号随时一键切换。
            </p>
            <p class="admin-hint">
              OAuth 凭据仅保存在{{ chatgpt.mode === 'bridge' ? ' Mac 本机受保护存储' : '本机受保护存储' }}，切号后无需重启服务，下次对话立即使用新账号。
            </p>
          </template>
        </article>
      </div>
    </div>
  </section>
</template>
