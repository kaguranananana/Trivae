<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { useEventListener } from '@vueuse/core'
import { adminApi } from '@/api/admin'
import type { AdminAuthStatusDTO, AdminTabId } from '@/types/admin'
import { readAdminTabFromUrl, writeAdminUrl } from '@/utils/url'
import AdminGroupsTab from './AdminGroupsTab.vue'
import AdminLogsTab from './AdminLogsTab.vue'
import AdminMemoryTab from './AdminMemoryTab.vue'
import AdminSetupTab from './AdminSetupTab.vue'
import AdminModelsTab from './AdminModelsTab.vue'
import AdminOverviewTab from './AdminOverviewTab.vue'
import AdminTracesTab from './AdminTracesTab.vue'

const emit = defineEmits<{
  exit: [sessionId?: string]
  openDigest: []
}>()

const authStatus = ref<AdminAuthStatusDTO | null>(null)
const authLoading = ref(true)
const passwordInput = ref('')
const loginLoading = ref(false)
const loginError = ref('')
const logoutError = ref('')

const activeTab = ref<AdminTabId>(readAdminTabFromUrl())

const main = ref<HTMLElement | null>(null)
useEventListener(window, 'popstate', () => { activeTab.value = readAdminTabFromUrl() })
watch(activeTab, () => {
  if (main.value) main.value.scrollTop = 0
})

const navItems: Array<{ id: AdminTabId; label: string }> = [
  { id: 'overview', label: '总览' },
  { id: 'setup', label: '开始与导入' },
  { id: 'models', label: '模型配置' },
  { id: 'groups', label: '群聊与权限' },
  { id: 'memory', label: '长期记忆' },
  { id: 'traces', label: '查询详情' },
  { id: 'logs', label: '用量日志' },
]

function switchTab(tab: AdminTabId): void {
  activeTab.value = tab
  writeAdminUrl(tab)
}

async function checkAuth(): Promise<void> {
  authLoading.value = true
  loginError.value = ''
  try {
    authStatus.value = await adminApi.authStatus()
  } catch (err) {
    authStatus.value = null
    loginError.value = err instanceof Error ? err.message : String(err)
  } finally {
    authLoading.value = false
  }
}

async function submitLogin(): Promise<void> {
  if (!passwordInput.value.trim() || loginLoading.value) return
  loginLoading.value = true
  loginError.value = ''
  try {
    const res = await adminApi.login(passwordInput.value)
    passwordInput.value = ''
    authStatus.value = {
      auth_required: res.auth_required,
      authenticated: res.authenticated,
      local_only_blocked: false,
    }
  } catch (err) {
    loginError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loginLoading.value = false
  }
}

async function handleLogout(): Promise<void> {
  logoutError.value = ''
  try {
    await adminApi.logout()
  } catch (err) {
    logoutError.value = err instanceof Error ? err.message : String(err)
    return
  }
  await checkAuth()
}

onMounted(() => {
  void checkAuth()
})
</script>

<template>
  <div class="admin-shell" data-testid="admin-console">
    <aside class="admin-sidebar" aria-label="管理后台导航">
      <div class="admin-brand-row">
        <div class="admin-brand-main">
          <img src="/favicon.svg" alt="" aria-hidden="true" class="brand-icon" />
          <span class="brand-wordmark">Trivae</span>
          <span class="admin-badge">管理后台</span>
        </div>
        <button type="button" class="admin-btn ghost small" data-testid="admin-back-to-chat" @click="emit('exit')">
          ← 返回对话
        </button>
      </div>

      <nav class="admin-nav">
        <button
          v-for="item in navItems"
          :key="item.id"
          type="button"
          class="admin-nav-btn"
          :class="{ active: activeTab === item.id }"
          :aria-current="activeTab === item.id ? 'page' : undefined"
          :data-testid="`admin-nav-${item.id}`"
          @click="switchTab(item.id)"
        >
          {{ item.label }}
        </button>
      </nav>

      <div v-if="authStatus?.auth_required && authStatus.authenticated" class="admin-sidebar-foot">
        <p v-if="logoutError" class="admin-banner error" role="alert" data-testid="admin-logout-error">{{ logoutError }}</p>
        <button type="button" class="admin-btn ghost small" @click="handleLogout">退出后台登录</button>
      </div>
    </aside>

    <main ref="main" class="admin-main">
      <div v-if="authLoading" class="admin-gate-card">正在检查后台访问权限…</div>

      <div v-else-if="!authStatus" class="admin-gate-card" role="alert">
        <p>{{ loginError }}</p>
        <button class="admin-btn secondary" @click="checkAuth">重新验证</button>
      </div>
      <div v-else-if="authStatus.local_only_blocked" class="admin-gate-card" role="alert">
        <h2>后台已禁用远程免密访问</h2>
        <p class="admin-muted">当前服务监听在非本机地址，请在环境变量配置 <code>TRIVAE_ADMIN_PASSWORD</code> 后重启服务。</p>
        <button type="button" class="admin-btn secondary" @click="emit('exit')">返回对话界面</button>
      </div>

      <div v-else-if="authStatus && !authStatus.authenticated" class="admin-gate-card" data-testid="admin-login-gate">
        <h2>验证管理后台口令</h2>
        <p class="admin-muted">修改模型配置、开放群聊权限与查看全库 Trace 需要管理员口令。</p>
        <form class="admin-form" @submit.prevent="submitLogin">
          <label class="admin-field">
            <span>管理口令（TRIVAE_ADMIN_PASSWORD）</span>
            <input
              v-model="passwordInput"
              type="password"
              autocomplete="current-password"
              placeholder="请输入管理口令"
              data-testid="admin-password-input"
            />
          </label>
          <div v-if="loginError" class="admin-banner error" role="alert">{{ loginError }}</div>
          <div class="admin-actions-row">
            <button type="submit" class="admin-btn primary" :disabled="loginLoading" data-testid="admin-login-submit">
              {{ loginLoading ? '验证中…' : '进入管理后台' }}
            </button>
            <button type="button" class="admin-btn ghost" @click="emit('exit')">返回对话</button>
          </div>
        </form>
      </div>

      <template v-else>
        <AdminOverviewTab v-if="activeTab === 'overview'" @navigate="switchTab" @open-digest="emit('openDigest')" />
        <AdminSetupTab v-else-if="activeTab === 'setup'" @navigate="switchTab" @ask="emit('exit', $event)" />
        <AdminModelsTab v-else-if="activeTab === 'models'" />
        <AdminGroupsTab v-else-if="activeTab === 'groups'" />
        <AdminMemoryTab v-else-if="activeTab === 'memory'" />
        <AdminTracesTab v-else-if="activeTab === 'traces'" />
        <AdminLogsTab v-else />
      </template>
    </main>
  </div>
</template>
