<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useIntervalFn } from '@vueuse/core'
import { adminApi } from '@/api/admin'
import { errorMessage } from '@/api/http'
import type { ChatGPTAccountDTO, ChatGPTAccountsStatusDTO } from '@/types/admin'

const emit = defineEmits<{
  'catalog-changed': []
}>()

const chatgpt = ref<ChatGPTAccountsStatusDTO | null>(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
let awaitingLoginCompletion = false

const { pause: stopLoginPolling, resume: startLoginPolling } = useIntervalFn(
  () => {
    void pollAccounts()
  },
  2000,
  { immediate: false },
)

const statusBadge = computed(() => {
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

const actionsDisabled = computed(() => {
  const state = chatgpt.value
  return busy.value || !state || state.login_in_progress || (state.mode === 'bridge' && state.bridge_online === false)
})

function isActiveAccount(account: ChatGPTAccountDTO): boolean {
  const active = chatgpt.value?.active_account || chatgpt.value?.selected_account
  return !!active && account.account_id === active
}

function shortAccountId(accountId: string): string {
  if (accountId.length <= 18) return accountId
  return `${accountId.slice(0, 8)}…${accountId.slice(-6)}`
}

function applyState(state: ChatGPTAccountsStatusDTO | null): void {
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
    notice.value = ''
    error.value = state.error || '本机 ChatGPT 桥接离线，无法确认授权状态。'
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
      error.value = `授权未完成：${state.last_login_error}`
      notice.value = ''
    } else if (state.last_login_account_id) {
      error.value = ''
      notice.value = 'ChatGPT 账号登录完成，已立即生效。'
      emit('catalog-changed')
    } else {
      notice.value = ''
      emit('catalog-changed')
    }
  }
}

async function pollAccounts(): Promise<void> {
  try {
    applyState(await adminApi.chatgptAccounts())
  } catch (err) {
    awaitingLoginCompletion = false
    notice.value = ''
    error.value = errorMessage(err)
    stopLoginPolling()
  }
}

async function load(): Promise<void> {
  if (typeof adminApi.chatgptAccounts !== 'function') return
  busy.value = true
  error.value = ''
  try {
    const res = await adminApi.chatgptAccounts()
    if (res) applyState(res)
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = false
  }
}

async function selectAccount(account: ChatGPTAccountDTO): Promise<void> {
  if (actionsDisabled.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    applyState(await adminApi.selectChatGPTAccount(account.account_id))
    emit('catalog-changed')
    notice.value = `已切换至 ${account.email || shortAccountId(account.account_id)}，下次提问立即生效。`
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = false
  }
}

async function startLogin(options: { new_account?: boolean; account_id?: string }): Promise<void> {
  if (actionsDisabled.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.loginChatGPTAccount(options)
    awaitingLoginCompletion = true
    applyState(res)
    if (res.login_in_progress) {
      notice.value = res.mode === 'bridge'
        ? '已在 Mac 系统浏览器打开授权页，完成登录后将自动刷新并生效。'
        : '已在系统浏览器打开授权页，完成登录后将自动刷新并生效。'
    }
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = false
  }
}

async function logoutAccount(account: ChatGPTAccountDTO): Promise<void> {
  if (actionsDisabled.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await adminApi.logoutChatGPTAccount(account.account_id)
    applyState(res)
    emit('catalog-changed')
    notice.value = res.warning
      ? `本地令牌已清除（${res.warning}）`
      : `已退出 ${account.email || shortAccountId(account.account_id)}。`
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void load()
})

defineExpose({ load })
</script>

<template>
  <article v-if="chatgpt || error" class="admin-card" data-testid="admin-chatgpt-accounts-card">
    <div class="admin-card-head admin-card-head-wrap">
      <div class="admin-account-title">
        <h3>ChatGPT 订阅账号</h3>
        <span class="admin-pill" :class="statusBadge.tone">{{ statusBadge.label }}</span>
      </div>
      <div class="admin-actions-row">
        <button
          type="button"
          class="admin-btn primary small"
          data-testid="admin-chatgpt-login-new"
          :disabled="actionsDisabled"
          @click="startLogin({ new_account: true })"
        >
          {{ chatgpt?.login_in_progress ? '等待浏览器授权…' : '＋ 登录新账号' }}
        </button>
        <button
          type="button"
          class="admin-btn secondary small"
          data-testid="admin-chatgpt-refresh"
          :disabled="busy"
          @click="load"
        >
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="admin-banner error" role="alert">{{ error }}</div>
    <div v-if="notice" class="admin-banner success" role="status">{{ notice }}</div>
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
              :disabled="actionsDisabled"
              @click="selectAccount(account)"
            >
              切换到此账号
            </button>
            <button
              v-if="!account.signed_in || !account.plan_usage_enabled"
              type="button"
              class="admin-btn secondary small"
              :data-testid="`admin-chatgpt-relogin-${account.account_id}`"
              :disabled="actionsDisabled"
              @click="startLogin({ new_account: false, account_id: account.account_id })"
            >
              重新登录
            </button>
            <button
              v-if="account.signed_in"
              type="button"
              class="admin-btn ghost small"
              :data-testid="`admin-chatgpt-logout-${account.account_id}`"
              :disabled="actionsDisabled"
              @click="logoutAccount(account)"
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
</template>
