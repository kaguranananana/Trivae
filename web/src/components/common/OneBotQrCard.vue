<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useIntervalFn } from '@vueuse/core'
import { errorMessage, parseApiErrorDetail } from '@/api/http'
import { formatClockSeconds } from '@/utils/format'

const QR_VALID_MS = 115_000

const props = withDefaults(
  defineProps<{
    endpoint: string
    refreshEndpoint: string
    credentials?: RequestCredentials
    title: string
    rootTestId: string
    testIdPrefix: string
    variant?: 'system' | 'admin'
    remainingHintSuffix?: string
    expiredHintSuffix?: string
    idleHint?: string
  }>(),
  {
    credentials: undefined,
    variant: 'system',
    remainingHintSuffix: '扫码确认后自动上线补漏',
    expiredHintSuffix: '已超过有效期，请重新生成后再扫码',
    idleHint: '扫码确认后将自动检测上线并补漏',
  },
)

const emit = defineEmits<{
  reconnected: []
}>()

const qrObjectUrl = ref<string | null>(null)
const qrUpdatedAtMs = ref<number | null>(null)
const qrLoading = ref(false)
const qrError = ref('')
const qrNowMs = ref(Date.now())

const { pause: stopQrClock, resume: startQrClockLoop } = useIntervalFn(
  () => {
    qrNowMs.value = Date.now()
  },
  1000,
  { immediate: false },
)

const qrRemainingSeconds = computed(() => {
  if (!qrUpdatedAtMs.value) return null
  return Math.max(0, Math.ceil((qrUpdatedAtMs.value + QR_VALID_MS - qrNowMs.value) / 1000))
})

const qrExpired = computed(() => qrRemainingSeconds.value !== null && qrRemainingSeconds.value <= 0)

function startQrClock(): void {
  qrNowMs.value = Date.now()
  startQrClockLoop()
}

function revokeQr(): void {
  stopQrClock()
  if (qrObjectUrl.value) {
    URL.revokeObjectURL(qrObjectUrl.value)
    qrObjectUrl.value = null
  }
  qrUpdatedAtMs.value = null
}

async function fetchQr(forceRefresh = false): Promise<void> {
  if (qrLoading.value) return
  qrLoading.value = true
  qrError.value = ''
  try {
    const url = forceRefresh ? props.refreshEndpoint : `${props.endpoint}?t=${Date.now()}`
    const response = await fetch(url, {
      method: forceRefresh ? 'POST' : 'GET',
      cache: 'no-store',
      ...(props.credentials ? { credentials: props.credentials } : {}),
    })
    if (!response.ok) {
      const { message, errorCode } = await parseApiErrorDetail(response, `二维码加载失败（${response.status}）`)
      if (response.status === 409 && errorCode !== 'QR_REFRESH_IN_PROGRESS') {
        revokeQr()
        emit('reconnected')
        return
      }
      qrError.value = message
      return
    }
    const updatedHeader = response.headers.get('X-QR-Updated-At')
    const blob = await response.blob()
    revokeQr()
    qrObjectUrl.value = URL.createObjectURL(blob)
    qrUpdatedAtMs.value = updatedHeader && /^\d+$/.test(updatedHeader) ? Number(updatedHeader) : Date.now()
    startQrClock()
  } catch (error) {
    qrError.value = errorMessage(error, '网络异常，无法读取二维码')
  } finally {
    qrLoading.value = false
  }
}

onMounted(() => {
  void fetchQr(false)
})

onBeforeUnmount(revokeQr)
</script>

<template>
  <section class="onebot-qr-card" :class="`is-${variant}`" :data-testid="rootTestId">
    <div class="onebot-qr-head">
      <strong v-if="variant === 'admin'">{{ title }}</strong>
      <span v-else>{{ title }}</span>
      <button
        type="button"
        :class="variant === 'admin' ? 'admin-btn ghost small' : 'onebot-qr-refresh'"
        :disabled="qrLoading"
        :data-testid="`${testIdPrefix}-refresh`"
        @click="fetchQr(true)"
      >
        {{ qrLoading ? '生成中…' : '重新生成二维码' }}
      </button>
    </div>

    <div class="onebot-qr-frame" :class="{ 'is-expired': qrExpired }">
      <img
        v-if="qrObjectUrl"
        :src="qrObjectUrl"
        alt="NapCat QQ 登录二维码"
        class="onebot-qr-image"
        :data-testid="`${testIdPrefix}-image`"
      />
      <div v-else-if="qrLoading" class="onebot-qr-placeholder">正在拉取最新二维码…</div>
      <div v-else class="onebot-qr-placeholder text-danger">{{ qrError || '暂无可用二维码' }}</div>
      <button
        v-if="qrObjectUrl && qrExpired"
        type="button"
        class="onebot-qr-expired-overlay"
        :disabled="qrLoading"
        :data-testid="`${testIdPrefix}-expired-overlay`"
        @click="fetchQr(true)"
      >
        <span>二维码已过期</span>
        <span class="onebot-qr-expired-cta">{{ qrLoading ? '生成中…' : '点击重新生成' }}</span>
      </button>
    </div>

    <p v-if="qrError && qrObjectUrl" class="onebot-qr-error" role="alert">{{ qrError }}</p>
    <p class="onebot-qr-hint" :class="{ 'text-danger': qrExpired, 'is-danger': qrExpired }">
      <template v-if="qrUpdatedAtMs && qrExpired">
        生成于 {{ formatClockSeconds(qrUpdatedAtMs) }} · {{ expiredHintSuffix }}
      </template>
      <template v-else-if="qrUpdatedAtMs && qrRemainingSeconds !== null">
        生成于 {{ formatClockSeconds(qrUpdatedAtMs) }} · 剩余约 {{ qrRemainingSeconds }} 秒 · {{ remainingHintSuffix }}
      </template>
      <template v-else>
        {{ idleHint }}
      </template>
    </p>
  </section>
</template>
