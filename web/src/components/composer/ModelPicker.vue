<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import { errorMessage } from '@/api/http'
import type { ChatModelProfileDTO, ChatModelSelection, ChatModelsResponseDTO } from '@/types/contracts'

const STORAGE_KEY = 'trivae:chat-model-selection'
const STORAGE_VERSION = 2

const props = defineProps<{
  fallbackModel?: string | null
  fallbackStatus?: string | null
  weflowMode?: boolean
  disabled?: boolean
}>()

const emit = defineEmits<{
  'update:selection': [selection: ChatModelSelection | null]
  'open-admin': []
}>()

const root = ref<HTMLElement | null>(null)
const open = ref(false)
const loading = ref(false)
const loadError = ref('')
const catalog = ref<ChatModelsResponseDTO | null>(null)
const chosenProfileId = ref<string | null>(null)
const chosenEffort = ref<string | null>(null)
const hasUserChoice = ref(false)
let migratedLegacyStorage = false

function readStored(): ChatModelSelection | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as { version?: unknown; profileId?: unknown; reasoningEffort?: unknown } | null
    if (!parsed || typeof parsed !== 'object') return null
    const profileId = typeof parsed.profileId === 'string' && parsed.profileId.trim() ? parsed.profileId.trim() : null
    const isV2 = parsed.version === STORAGE_VERSION
    if (!isV2) migratedLegacyStorage = true
    const reasoningEffort = isV2 && typeof parsed.reasoningEffort === 'string' && parsed.reasoningEffort.trim()
      ? parsed.reasoningEffort.trim()
      : null
    return profileId || reasoningEffort ? { profileId, reasoningEffort } : null
  } catch {
    return null
  }
}

function writeStored(selection: ChatModelSelection | null): void {
  try {
    if (!selection || (!selection.profileId && !selection.reasoningEffort)) {
      window.localStorage.removeItem(STORAGE_KEY)
      return
    }
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ version: STORAGE_VERSION, ...selection }))
  } catch {
    return
  }
}

const profiles = computed(() => catalog.value?.profiles ?? [])

const activeProfile = computed<ChatModelProfileDTO | null>(() => {
  const list = profiles.value
  if (!list.length) return null
  if (chosenProfileId.value) {
    const found = list.find(p => p.id === chosenProfileId.value && p.ready)
    if (found) return found
  }
  if (catalog.value?.active_profile_id) {
    const serverDefault = list.find(p => p.id === catalog.value?.active_profile_id)
    if (serverDefault) return serverDefault
  }
  if (catalog.value?.active_model && !catalog.value.active_profile_id) {
    return null
  }
  return list.find(p => p.ready) ?? list[0] ?? null
})

const supportedEfforts = computed(() => activeProfile.value?.supported_reasoning_efforts ?? [])

const activeEffort = computed<string | null>(() => {
  const profile = activeProfile.value
  if (!profile || !profile.supported_reasoning_efforts.length) return null
  if (chosenEffort.value && profile.supported_reasoning_efforts.includes(chosenEffort.value)) {
    return chosenEffort.value
  }
  const serverEffective = profile.effective_reasoning_effort
    ?? (catalog.value?.active_profile_id === profile.id ? catalog.value.active_reasoning_effort : null)
  if (serverEffective && profile.supported_reasoning_efforts.includes(serverEffective)) {
    return serverEffective
  }
  return profile.default_reasoning_effort ?? null
})

const triggerLabel = computed(() => {
  const profile = activeProfile.value
  if (profile) return profile.id
  if (catalog.value?.status === 'ready' && catalog.value.active_model) return catalog.value.active_model
  if (props.fallbackStatus === 'ready' && props.fallbackModel) return props.fallbackModel
  return '配置模型'
})

const isReady = computed(() => {
  if (activeProfile.value) return activeProfile.value.ready
  if (catalog.value) return catalog.value.status === 'ready'
  return props.fallbackStatus === 'ready'
})

function emitSelection(): void {
  const profile = activeProfile.value
  if (!profile || !profile.ready || !hasUserChoice.value) {
    emit('update:selection', null)
    return
  }
  const serverEffective = profile.effective_reasoning_effort
    ?? (catalog.value?.active_profile_id === profile.id ? catalog.value.active_reasoning_effort : null)
  const rawExplicit = chosenEffort.value && profile.supported_reasoning_efforts.includes(chosenEffort.value)
    ? chosenEffort.value
    : null
  const explicitEffort = rawExplicit !== null && serverEffective != null && rawExplicit === serverEffective
    ? null
    : rawExplicit
  const matchesServerDefault = profile.id === catalog.value?.active_profile_id && explicitEffort === null
  emit('update:selection', matchesServerDefault ? null : { profileId: profile.id, reasoningEffort: explicitEffort })
}

function reconcileWithCatalog(): void {
  const data = catalog.value
  if (!data) return
  if (chosenProfileId.value) {
    const matched = data.profiles.find(p => p.id === chosenProfileId.value && p.ready)
    if (!matched) {
      chosenProfileId.value = null
      chosenEffort.value = null
      hasUserChoice.value = false
      migratedLegacyStorage = false
      writeStored(null)
    } else if (chosenEffort.value && !matched.supported_reasoning_efforts.includes(chosenEffort.value)) {
      chosenEffort.value = null
      migratedLegacyStorage = false
      writeStored({ profileId: chosenProfileId.value, reasoningEffort: null })
    } else if (migratedLegacyStorage) {
      migratedLegacyStorage = false
      writeStored({ profileId: chosenProfileId.value, reasoningEffort: chosenEffort.value })
    }
  } else if (migratedLegacyStorage) {
    migratedLegacyStorage = false
    writeStored(null)
  }
  emitSelection()
}

async function refresh(): Promise<void> {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  try {
    catalog.value = await api.models()
    reconcileWithCatalog()
  } catch (error) {
    loadError.value = errorMessage(error)
  } finally {
    loading.value = false
  }
}

function selectProfile(profile: ChatModelProfileDTO): void {
  if (!profile.ready) return
  chosenProfileId.value = profile.id
  chosenEffort.value = null
  hasUserChoice.value = true
  writeStored({ profileId: chosenProfileId.value, reasoningEffort: null })
  emitSelection()
}

function selectEffort(effort: string): void {
  const profile = activeProfile.value
  if (!profile || !profile.ready || !profile.supported_reasoning_efforts.includes(effort)) return
  chosenProfileId.value = profile.id
  chosenEffort.value = effort
  hasUserChoice.value = true
  writeStored({ profileId: chosenProfileId.value, reasoningEffort: chosenEffort.value })
  emitSelection()
}

function toggle(): void {
  if (props.disabled) return
  open.value = !open.value
  if (open.value) void refresh()
}

function close(): void {
  open.value = false
}

function openAdmin(): void {
  open.value = false
  emit('open-admin')
}

function providerLabel(provider: string): string {
  if (provider === 'chatgpt-plan') return 'ChatGPT 订阅'
  if (provider === 'deepseek') return 'DeepSeek'
  return 'OpenAI 兼容'
}

function unavailableTag(profile: ChatModelProfileDTO): string {
  if (profile.error_code === 'CHATGPT_BRIDGE_OFFLINE') return '桥接离线'
  return '未配置'
}

function onDocumentClick(event: MouseEvent): void {
  if (!open.value || !root.value) return
  if (!root.value.contains(event.target as Node)) open.value = false
}

function onDocumentKeydown(event: KeyboardEvent): void {
  if (open.value && event.key === 'Escape') open.value = false
}

watch(() => props.fallbackModel, () => {
  if (!open.value) void refresh()
})

onMounted(() => {
  const stored = readStored()
  if (stored) {
    chosenProfileId.value = stored.profileId
    chosenEffort.value = stored.reasoningEffort
    hasUserChoice.value = true
  }
  void refresh()
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onDocumentKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onDocumentKeydown)
})

defineExpose({ refresh, close })
</script>

<template>
  <div ref="root" class="model-picker">
    <button
      type="button"
      class="composer-model"
      :class="{ 'is-open': open, 'is-offline': !isReady }"
      :disabled="disabled"
      :aria-expanded="open"
      aria-haspopup="dialog"
      data-testid="chat-model-picker"
      title="切换对话模型与推理强度"
      @click="toggle"
    >
      <svg viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
        <path d="M10 2 2 6l8 4 8-4-8-4ZM2 10l8 4 8-4M2 14l8 4 8-4" stroke-linejoin="round" />
      </svg>
      <span class="composer-model-label">{{ triggerLabel }}</span>
      <span v-if="activeEffort && isReady" class="composer-model-effort" data-testid="chat-model-effort-badge">{{ activeEffort }}</span>
      <svg class="composer-model-chevron" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <path d="m4 6 4 4 4-4" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
    </button>

    <div
      v-if="open"
      class="model-popover"
      role="dialog"
      aria-label="选择对话模型与推理强度"
      data-testid="chat-model-popover"
    >
      <div class="model-popover-section">
        <div class="model-popover-label">选择模型</div>
        <div v-if="profiles.length" class="model-popover-list">
          <button
            v-for="p in profiles"
            :key="p.id"
            type="button"
            class="model-option"
            :class="{ 'is-selected': activeProfile?.id === p.id, 'is-disabled': !p.ready }"
            :disabled="!p.ready"
            :data-testid="`chat-model-option-${p.id}`"
            @click="selectProfile(p)"
          >
            <div class="model-option-main">
              <div class="model-option-title">
                <span class="model-option-name">{{ p.id }}</span>
                <span v-if="p.id !== p.model" class="model-option-sub">{{ p.model }}</span>
              </div>
              <div class="model-option-meta">
                <span>{{ providerLabel(p.provider) }}</span>
                <span v-if="catalog?.active_profile_id === p.id" class="model-option-tag">默认</span>
              </div>
              <p v-if="!p.ready && p.message" class="model-option-error">{{ p.message }}</p>
            </div>
            <span v-if="!p.ready" class="model-option-status is-offline">{{ unavailableTag(p) }}</span>
            <svg
              v-else-if="activeProfile?.id === p.id"
              class="model-option-check"
              viewBox="0 0 16 16"
              width="15"
              height="15"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              aria-hidden="true"
            >
              <path d="m3.5 8.5 3 3 6-6.5" stroke-linecap="round" stroke-linejoin="round" />
            </svg>
          </button>
        </div>
        <p v-else class="model-popover-empty">{{ loading ? '正在读取模型…' : weflowMode ? '请先配置本机问答模型。' : '暂无可用模型，请前往后台添加。' }}</p>
        <p v-if="loadError" class="model-option-error" role="alert">{{ loadError }}</p>
      </div>

      <div v-if="activeProfile && supportedEfforts.length" class="model-popover-section model-popover-efforts">
        <div class="model-popover-label">推理强度</div>
        <div class="effort-pills" role="group" aria-label="选择推理强度">
          <button
            v-for="item in supportedEfforts"
            :key="item"
            type="button"
            class="effort-pill"
            :class="{ 'is-active': activeEffort === item }"
            :data-testid="`chat-effort-option-${item}`"
            @click="selectEffort(item)"
          >
            <span>{{ item }}</span>
            <small v-if="activeProfile.default_reasoning_effort === item">默认</small>
          </button>
        </div>
      </div>

      <div class="model-popover-footer">
        <button type="button" class="model-popover-link subtle" :disabled="loading" @click="refresh">
          {{ loading ? '刷新中…' : '刷新状态' }}
        </button>
        <button v-if="!weflowMode" type="button" class="model-popover-link" data-testid="chat-model-settings" @click="openAdmin">
          后台模型管理 →
        </button>
      </div>
    </div>
  </div>
</template>
