<script setup lang="ts">
import { ref } from 'vue'
import { useScopeStore } from '@/stores/scope'
import ConversationSidebar from '@/components/sidebar/ConversationSidebar.vue'
import SystemStatusBar from '@/components/sidebar/SystemStatusBar.vue'
import type { SystemStatusDTO } from '@/types/contracts'

defineProps<{
  sidebarOpen: boolean
  isMobile: boolean
}>()

const emit = defineEmits<{
  closeSidebar: []
  collapseSidebar: []
  openDigest: []
  openAdmin: []
  openConversation: [conversationId: string]
  newChat: []
  deleted: [conversationId: string]
  archived: [payload: { conversationId: string; title: string }]
  statusChange: [status: SystemStatusDTO | null]
}>()

const scopeStore = useScopeStore()
const navigation = ref<HTMLElement | null>(null)
const sidebarClose = ref<HTMLButtonElement | null>(null)
const systemStatusBar = ref<InstanceType<typeof SystemStatusBar> | null>(null)

defineExpose({
  getNavigationEl: () => navigation.value,
  focusClose: () => sidebarClose.value?.focus(),
  refreshStatus: (options?: { silent?: boolean }) => systemStatusBar.value?.refreshStatus(options),
  openStatusPanel: () => systemStatusBar.value?.openPanel(),
})
</script>

<template>
  <button
    v-if="sidebarOpen"
    type="button"
    class="sidebar-backdrop"
    tabindex="-1"
    aria-label="关闭导航"
    @click="emit('closeSidebar')"
  />

  <aside
    id="chat-navigation"
    ref="navigation"
    class="chat-navigation"
    aria-label="聊天导航"
    :role="sidebarOpen && isMobile ? 'dialog' : undefined"
    :aria-modal="sidebarOpen && isMobile ? true : undefined"
  >
    <div class="sidebar-brand">
      <span class="brand-lockup">
        <img src="/favicon.svg" alt="" aria-hidden="true" class="brand-icon" />
        <span class="brand-wordmark">Trivae</span>
      </span>
      <span v-if="scopeStore.weflowMode" class="weflow-badge">微信历史</span>
      <div v-else class="sidebar-brand-actions">
        <button type="button" class="sidebar-nav-btn" data-testid="open-digest-btn" title="查看每日精选日报" @click="emit('openDigest')">
          日报
        </button>
        <button type="button" class="sidebar-nav-btn" data-testid="open-admin-btn" title="打开管理后台" @click="emit('openAdmin')">
          后台
        </button>
      </div>
      <button ref="sidebarClose" type="button" class="icon-button" aria-label="收起侧栏" title="收起侧栏" @click="emit('collapseSidebar')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <rect x="3" y="4" width="18" height="16" rx="3" />
          <path d="M9 4v16m6-11-3 3 3 3" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </button>
    </div>
    <ConversationSidebar
      @open="emit('openConversation', $event)"
      @new-chat="emit('newChat')"
      @deleted="emit('deleted', $event)"
      @archived="emit('archived', $event)"
    />
    <SystemStatusBar ref="systemStatusBar" @status-change="emit('statusChange', $event)" />
  </aside>
</template>
