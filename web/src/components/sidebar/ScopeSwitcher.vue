<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { onClickOutside, useEventListener } from '@vueuse/core'
import { storeToRefs } from 'pinia'
import { useScopeStore } from '@/stores/scope'
import { navigationSelectionsEqual, type SelectedSourceScope } from '@/utils/scope'

const props = defineProps<{
  label: string
  title: string
}>()

const emit = defineEmits<{
  select: [selection: SelectedSourceScope]
  manage: []
}>()

const scopeStore = useScopeStore()
const { sessions, weflowMode, selectedSourceScope, catalogLoading, catalogError } = storeToRefs(scopeStore)

const open = ref(false)
const search = ref('')
const rootEl = ref<HTMLElement | null>(null)
const triggerEl = ref<HTMLButtonElement | null>(null)
const searchInput = ref<HTMLInputElement | null>(null)

const isAllSelected = computed(() => navigationSelectionsEqual(selectedSourceScope.value, { kind: 'all' }))

function groupId(sessionId: string): string {
  return sessionId.replace(/^wechat:/, '').replace(/@chatroom$/, '')
}

const currentGroup = computed(() => {
  if (!weflowMode.value) return props.label
  const selection = selectedSourceScope.value
  if (selection?.kind !== 'session') return '选择微信群'
  const duplicate = sessions.value.some(s => s.name === props.label && s.session_id !== selection.sessionId)
  return duplicate ? `微信 · ${groupId(selection.sessionId)} · ${props.label}` : `微信 · ${props.label}`
})

const filteredSessions = computed(() => {
  const query = search.value.trim().toLocaleLowerCase()
  if (!query) return sessions.value
  return sessions.value.filter((session) => session.name.toLocaleLowerCase().includes(query) || session.session_id.toLowerCase().includes(query))
})

function toggle(): void {
  open.value = !open.value
}

defineExpose({ toggle })

function close(restoreFocus = false): void {
  if (!open.value) return
  open.value = false
  if (restoreFocus) void nextTick(() => triggerEl.value?.focus())
}

function choose(selection: SelectedSourceScope): void {
  open.value = false
  search.value = ''
  emit('select', selection)
}

function isCurrent(selection: SelectedSourceScope): boolean {
  return navigationSelectionsEqual(selectedSourceScope.value, selection)
}

watch(open, (isOpen) => {
  if (!isOpen) {
    search.value = ''
    return
  }
  void nextTick(() => {
    if (window.innerWidth > 760) searchInput.value?.focus()
  })
})

onClickOutside(rootEl, () => close(false))
useEventListener(
  window,
  'keydown',
  (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || !open.value) return
    event.preventDefault()
    event.stopImmediatePropagation()
    close(true)
  },
  { capture: true },
)
</script>

<template>
  <div ref="rootEl" class="scope-switcher" data-testid="source-scope-sidebar">
    <button
      ref="triggerEl"
      type="button"
      class="scope-chip"
      :class="{ open }"
      data-testid="current-scope"
      :title="weflowMode ? currentGroup : props.title"
      aria-haspopup="dialog"
      :aria-expanded="open"
      @click="toggle"
    >
      <svg v-if="isAllSelected" class="scope-chip-icon" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <circle cx="10" cy="10" r="7" />
        <path d="M3.5 10h13M10 3a10.5 10.5 0 0 1 0 14M10 3a10.5 10.5 0 0 0 0 14" />
      </svg>
      <svg v-else class="scope-chip-icon" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <path d="M6.5 4.5 5 15.5M14 4.5l-1.5 11M3.5 8h13M2.8 12.5h13" />
      </svg>
      <span class="scope-chip-label">{{ currentGroup }}</span>
      <svg class="scope-chip-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <path d="m4.5 6.5 3.5 3.5 3.5-3.5" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
    </button>

    <div
      v-if="open"
      class="scope-popover"
      role="dialog"
      aria-label="选择聊天范围"
    >
      <div class="scope-popover-search">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <circle cx="9" cy="9" r="5.5" />
          <path d="m13.5 13.5 3 3" stroke-linecap="round" />
        </svg>
        <input
          ref="searchInput"
          v-model="search"
          type="search"
          aria-label="搜索聊天范围"
          placeholder="搜索群名或群号"
          autocomplete="off"
        />
      </div>

      <nav class="scope-popover-list" aria-label="聊天范围列表">
        <button
          v-if="!weflowMode"
          type="button"
          class="scope-option"
          :class="{ selected: isCurrent({ kind: 'all' }) }"
          :aria-pressed="isCurrent({ kind: 'all' })"
          data-testid="scope-all"
          @click="choose({ kind: 'all' })"
        >
          <span class="scope-option-glyph" aria-hidden="true">
            <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6">
              <circle cx="10" cy="10" r="7" />
              <path d="M3.5 10h13M10 3a10.5 10.5 0 0 1 0 14M10 3a10.5 10.5 0 0 0 0 14" />
            </svg>
          </span>
          <span class="truncate">全部群聊</span>
          <svg v-if="isCurrent({ kind: 'all' })" class="scope-check" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
            <path d="m3.5 8.5 3 3 6-6.5" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>

        <div v-if="!weflowMode && sessions.length > 0" class="scope-popover-divider" />

        <button
          v-for="session in filteredSessions"
          :key="session.session_id"
          type="button"
          class="scope-option"
          :class="{ selected: isCurrent({ kind: 'session', sessionId: session.session_id }) }"
          :aria-pressed="isCurrent({ kind: 'session', sessionId: session.session_id })"
          :title="weflowMode ? `${session.name} · ${session.session_id}` : session.name"
          :data-testid="`scope-session-${session.session_id}`"
          @click="choose({ kind: 'session', sessionId: session.session_id })"
        >
          <span class="scope-option-glyph" aria-hidden="true">#</span>
          <span class="truncate">{{ session.name }}</span>
          <small v-if="weflowMode" class="scope-number truncate">{{ groupId(session.session_id) }}</small>
          <small v-else-if="session.platform === 'qq' && session.name !== session.session_id.slice(3)" class="scope-number">{{ session.session_id.slice(3) }}</small>
          <svg
            v-if="isCurrent({ kind: 'session', sessionId: session.session_id })"
            class="scope-check"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            aria-hidden="true"
          >
            <path d="m3.5 8.5 3 3 6-6.5" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>

        <div v-if="catalogLoading" class="sidebar-hint" data-testid="scope-loading">正在加载群聊…</div>
        <div v-else-if="catalogError" class="sidebar-hint text-error" role="alert" data-testid="scope-error">
          群聊加载失败：{{ catalogError }}
        </div>
        <div v-else-if="search.trim() && !filteredSessions.length" class="sidebar-hint">没有匹配的群聊</div>
      </nav>
      <div class="scope-manage">
        <span>已入库 {{ sessions.length }} 个群聊</span>
        <button v-if="!weflowMode" type="button" data-testid="scope-manage" @click="close(); emit('manage')">管理群聊与采集 →</button>
      </div>
    </div>
  </div>
</template>
