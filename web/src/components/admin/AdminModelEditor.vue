<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { adminApi } from '@/api/admin'
import { errorMessage } from '@/api/http'
import type { ModelCapabilitiesDTO, ModelProfileInput, ModelProfileStatusDTO } from '@/types/admin'

const props = defineProps<{
  initialProfile: ModelProfileStatusDTO | null
  profiles: ModelProfileStatusDTO[]
  saving: boolean
  saveError: string
}>()

const emit = defineEmits<{
  save: [payload: { profile: ModelProfileInput; edit: boolean }]
  cancel: []
  'clear-error': []
}>()

const editing = computed(() => props.initialProfile !== null)

function buildInitialForm(p: ModelProfileStatusDTO | null): ModelProfileInput {
  return {
    id: p?.id ?? '',
    provider: p?.provider ?? 'openai-compatible',
    model: p?.model ?? '',
    base_url: p?.auth_type === 'api_key' ? p.base_url : '',
    api_key: '',
    model_context_window_tokens: p?.model_context_window_tokens ? String(p.model_context_window_tokens) : '',
  }
}

const form = ref<ModelProfileInput>(buildInitialForm(props.initialProfile))
const testingDraft = ref(false)
const draftNotice = ref('')
const draftError = ref('')
const discoveringModels = ref(false)
const discoveredModels = ref<string[]>([])
const discoveredCapabilities = ref<Record<string, ModelCapabilitiesDTO>>({})
const discoveredTotal = ref(0)
const discoverError = ref('')
const modelFilter = ref('')

let discoverRequestSeq = 0
let draftCheckRequestSeq = 0

const displayedError = computed(() => draftError.value || props.saveError)

const filteredDiscoveredModels = computed(() => {
  const query = modelFilter.value.trim().toLowerCase()
  if (!query) return discoveredModels.value
  return discoveredModels.value.filter(item => item.toLowerCase().includes(query))
})

const canDiscoverModels = computed(() => {
  if (discoveringModels.value || props.saving || testingDraft.value) return false
  if (form.value.provider === 'chatgpt-plan') return true
  return Boolean(form.value.base_url.trim()) && Boolean(form.value.api_key.trim() || editing.value)
})

const canTestDraft = computed(() => {
  if (testingDraft.value || props.saving || discoveringModels.value) return false
  if (!form.value.model.trim()) return false
  if (form.value.provider === 'chatgpt-plan') return true
  return Boolean(form.value.base_url.trim()) && Boolean(form.value.api_key.trim() || editing.value)
})

const contextWindowPlaceholder = computed(() => {
  const modelId = form.value.model.trim()
  const detected = discoveredCapabilities.value[modelId]?.context_window_tokens
  if (detected) return `自动识别：${detected}（留空沿用）`
  if (editing.value) {
    const saved = props.profiles.find(p => p.id === form.value.id && p.model === modelId)
    if (saved?.discovered_context_window_tokens) {
      return `自动识别：${saved.discovered_context_window_tokens}（留空沿用）`
    }
  }
  return '留空自动识别，如 200000'
})

function discoverSignature(input: ModelProfileInput): string {
  return JSON.stringify([
    input.provider,
    input.provider === 'chatgpt-plan' ? '' : input.base_url.trim(),
    input.provider === 'chatgpt-plan' ? '' : input.api_key.trim(),
    editing.value ? input.id : '',
  ])
}

function draftSignature(input: ModelProfileInput): string {
  return JSON.stringify([discoverSignature(input), input.model.trim()])
}

function resetHelpers(): void {
  discoverRequestSeq += 1
  draftCheckRequestSeq += 1
  discoveringModels.value = false
  testingDraft.value = false
  discoveredModels.value = []
  discoveredCapabilities.value = {}
  discoveredTotal.value = 0
  discoverError.value = ''
  draftNotice.value = ''
  draftError.value = ''
  modelFilter.value = ''
}

watch(
  () => props.initialProfile,
  (next) => {
    form.value = buildInitialForm(next)
    resetHelpers()
  },
)

watch(
  () => discoverSignature(form.value),
  (next, prev) => {
    if (next === prev) return
    resetHelpers()
    emit('clear-error')
  },
)

watch(
  () => form.value.model.trim(),
  (next, prev) => {
    if (next === prev) return
    draftCheckRequestSeq += 1
    testingDraft.value = false
    draftNotice.value = ''
    draftError.value = ''
    emit('clear-error')
  },
)

function changeProvider(): void {
  form.value.api_key = ''
  form.value.base_url = form.value.provider === 'deepseek' ? 'https://api.deepseek.com' : ''
  resetHelpers()
  emit('clear-error')
}

async function fetchProviderModels(): Promise<void> {
  if (!canDiscoverModels.value) return
  const reqSeq = ++discoverRequestSeq
  const expectedSig = discoverSignature(form.value)
  discoveringModels.value = true
  discoverError.value = ''
  draftNotice.value = ''
  draftError.value = ''
  emit('clear-error')
  try {
    const res = await adminApi.discoverModels({
      provider: form.value.provider,
      base_url: form.value.provider === 'chatgpt-plan' ? undefined : form.value.base_url.trim(),
      api_key: form.value.provider === 'chatgpt-plan' ? undefined : form.value.api_key.trim(),
      profile_id: editing.value && form.value.id ? form.value.id : undefined,
    })
    if (reqSeq !== discoverRequestSeq || discoverSignature(form.value) !== expectedSig) return
    discoveredModels.value = res.models
    discoveredCapabilities.value = res.model_capabilities ?? {}
    discoveredTotal.value = res.total
    modelFilter.value = ''
    if (!res.models.length) {
      discoverError.value = '接口未返回可用模型，请直接手动输入模型 ID。'
    } else if (!form.value.model.trim() && res.models.length === 1) {
      form.value.model = res.models[0]!
    }
  } catch (err) {
    if (reqSeq !== discoverRequestSeq || discoverSignature(form.value) !== expectedSig) return
    discoveredModels.value = []
    discoveredCapabilities.value = {}
    discoveredTotal.value = 0
    discoverError.value = errorMessage(err)
  } finally {
    if (reqSeq === discoverRequestSeq) discoveringModels.value = false
  }
}

function pickDiscoveredModel(modelId: string): void {
  form.value.model = modelId
  draftNotice.value = ''
  draftError.value = ''
  emit('clear-error')
}

async function testDraftProfile(): Promise<void> {
  if (!canTestDraft.value) return
  const reqSeq = ++draftCheckRequestSeq
  const expectedSig = draftSignature(form.value)
  testingDraft.value = true
  draftError.value = ''
  draftNotice.value = ''
  emit('clear-error')
  try {
    const res = await adminApi.checkWebModel({
      draft: {
        id: editing.value ? form.value.id : '',
        provider: form.value.provider,
        model: form.value.model.trim(),
        base_url: form.value.provider === 'chatgpt-plan' ? '' : form.value.base_url.trim(),
        api_key: form.value.provider === 'chatgpt-plan' ? '' : form.value.api_key.trim(),
      },
    })
    if (reqSeq !== draftCheckRequestSeq || draftSignature(form.value) !== expectedSig) return
    draftNotice.value = `连接测试成功（${res.model}）。`
  } catch (err) {
    if (reqSeq !== draftCheckRequestSeq || draftSignature(form.value) !== expectedSig) return
    draftError.value = errorMessage(err)
  } finally {
    if (reqSeq === draftCheckRequestSeq) testingDraft.value = false
  }
}

function submitProfile(): void {
  const rawCtx = String(form.value.model_context_window_tokens ?? '').trim()
  const payload: ModelProfileInput = {
    id: form.value.id,
    provider: form.value.provider,
    model: form.value.model,
    base_url: form.value.base_url,
    api_key: form.value.api_key,
    ...(rawCtx || editing.value ? { model_context_window_tokens: rawCtx } : {}),
  }
  emit('save', { profile: payload, edit: editing.value })
}
</script>

<template>
  <form @submit.prevent="submitProfile">
    <fieldset class="admin-form" :disabled="saving || testingDraft">
      <label class="admin-field">
        <span>服务类型</span>
        <select v-model="form.provider" :disabled="editing" @change="changeProvider">
          <option value="openai-compatible">OpenAI 兼容接口</option>
          <option value="deepseek">DeepSeek</option>
          <option value="chatgpt-plan">ChatGPT 订阅</option>
        </select>
      </label>
      <template v-if="form.provider !== 'chatgpt-plan'">
        <label class="admin-field">
          <span>接口地址</span>
          <input v-model.trim="form.base_url" type="url" required placeholder="https://api.example.com/v1" />
        </label>
        <label class="admin-field">
          <span>API Key</span>
          <input
            v-model="form.api_key"
            type="password"
            :required="!editing"
            autocomplete="new-password"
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
          v-model.trim="form.model"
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
              :class="{ 'is-selected': form.model === modelId }"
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
          v-model.trim="form.model_context_window_tokens"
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
          v-model.trim="form.id"
          :disabled="editing"
          :required="editing"
          maxlength="64"
          placeholder="留空则按模型 ID 自动生成"
        />
      </label>
      <div v-if="draftNotice" class="admin-banner success" role="status" data-testid="admin-draft-check-notice">{{ draftNotice }}</div>
      <div v-if="displayedError" class="admin-banner error" role="alert">{{ displayedError }}</div>
      <div class="admin-actions-row">
        <button class="admin-btn primary" type="submit" data-testid="admin-save-profile">{{ saving ? '正在保存…' : '保存模型' }}</button>
        <button
          type="button"
          class="admin-btn secondary"
          data-testid="admin-test-draft"
          :disabled="!canTestDraft"
          @click="testDraftProfile"
        >
          {{ testingDraft ? '测试中…' : '测试连接' }}
        </button>
        <button class="admin-btn ghost" type="button" @click="emit('cancel')">取消</button>
      </div>
    </fieldset>
  </form>
</template>
