<script setup lang="ts">
import { ref, toRef, watch } from 'vue'
import AssistantTurn from '@/components/chat/AssistantTurn.vue'
import ScopeSwitcher from '@/components/sidebar/ScopeSwitcher.vue'
import { useScopeStore } from '@/stores/scope'
import { useFollowTail } from '@/composables/useFollowTail'
import type { ChatItem, ConversationBuffer } from '@/stores/chat'
import type { FollowUpQuote, SourceInspectionTarget } from '@/types/contracts'
import { splitQuotedUserMessage } from '@/utils/markdown'
import type { ScopeDisplay, SelectedSourceScope } from '@/utils/scope'

const props = defineProps<{
  currentBuffer: ConversationBuffer | null
  isCenteredEmpty: boolean
  inert: boolean
  isMobile: boolean
  sidebarOpen: boolean
  effectiveSidebarCollapsed: boolean
  scopeDisplay: ScopeDisplay
  onebotOfflineAlert: boolean
  onebotQrAvailable: boolean
  errorBanner: string
  catalogLoading: boolean
  catalogError: string | null
  catalogLoaded: boolean
  hasSessions: boolean
  activeSourceTurnId: string | null
  composerEnabled: boolean
}>()

const emit = defineEmits<{
  'expand-sidebar': []
  'select-scope': [selection: SelectedSourceScope]
  'open-admin-groups': []
  'open-admin-setup': []
  'open-system-status': []
  'dismiss-error': []
  'reload-catalog': []
  'retry-turn': [assistantId: string]
  'inspect-source': [target: SourceInspectionTarget]
  'quote-followup': [quote: FollowUpQuote]
  'fill-suggestion': [query: string]
}>()

const scopeStore = useScopeStore()
const switcher = ref<InstanceType<typeof ScopeSwitcher> | null>(null)
const suggestions = [
  {
    title: '近 24 小时有价值的讨论',
    query: '总结最近 24 小时群里最有价值的讨论，按话题整理关键结论，并标注原消息来源。',
  },
  {
    title: '最近一周的精华讨论',
    query: '梳理最近一周群里最有价值的讨论和干货，按主题归纳，并附上原消息来源。',
  },
  {
    title: '近期分享的资源与链接',
    query: '整理最近一周群里分享过哪些有价值的资源、文章、工具或链接，简要说明用途并标注来源。',
  },
]

const sidebarToggle = ref<HTMLButtonElement | null>(null)
const scrollContainer = ref<HTMLElement | null>(null)
const bufferRef = toRef(props, 'currentBuffer')
const { following, scrollToBottom, onContentMutated } = useFollowTail(scrollContainer, bufferRef)

watch(() => props.currentBuffer?.renderTick, () => onContentMutated(), { flush: 'post' })

function precedingQuestion(items: readonly ChatItem[] | undefined, index: number): string | null {
  const prev = items?.[index - 1]
  return prev?.role === 'user' ? prev.content : null
}

defineExpose({
  focusSidebarToggle: () => sidebarToggle.value?.focus(),
})
</script>

<template>
  <main class="chat-main" :class="{ 'is-empty-stage': isCenteredEmpty }" :inert="inert">
    <header class="chat-header">
      <button
        ref="sidebarToggle"
        type="button"
        class="icon-button sidebar-toggle"
        aria-label="展开侧栏"
        aria-controls="chat-navigation"
        :aria-expanded="isMobile ? sidebarOpen : !effectiveSidebarCollapsed"
        @click="emit('expand-sidebar')"
      >
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <rect x="3" y="4" width="18" height="16" rx="3" />
          <path d="M9 4v16" />
        </svg>
      </button>
      <span class="header-wordmark">
        <img src="/favicon.svg" alt="" aria-hidden="true" class="header-brand-icon" />
        <span>Trivae</span>
      </span>

      <div class="header-scope-wrap">
        <ScopeSwitcher
          ref="switcher"
          :label="scopeDisplay.label"
          :title="scopeDisplay.title"
          @select="emit('select-scope', $event)"
          @manage="emit('open-admin-groups')"
        />
        <button
          v-if="onebotOfflineAlert"
          type="button"
          class="header-offline-pill"
          data-testid="header-offline-pill"
          @click="emit('open-system-status')"
        >
          <span class="system-dot offline" aria-hidden="true" />
          <span>{{ onebotQrAvailable ? '采集断开 · 扫码' : '采集已断开' }}</span>
        </button>
      </div>
    </header>

    <div ref="scrollContainer" class="chat-scroll">
      <div class="conversation-content" :class="{ 'is-empty': !currentBuffer?.items.length }">
        <div v-if="errorBanner" class="chat-error" role="alert">
          <span>{{ errorBanner }}</span>
          <button type="button" class="chat-error-dismiss" aria-label="关闭错误提示" @click="emit('dismiss-error')">×</button>
        </div>
        <div v-if="currentBuffer && currentBuffer.scope === null" class="read-only-hint" data-testid="read-only-hint">
          此对话未标记聊天范围；内容可回放，但不能继续发送。
        </div>

        <div v-if="!currentBuffer && catalogLoading" class="welcome"><p>正在读取群聊…</p></div>
        <div v-else-if="!currentBuffer && catalogError" class="welcome">
          <button type="button" class="welcome-start" @click="emit('reload-catalog')">重新加载群聊</button>
        </div>
        <div v-else-if="(!currentBuffer || isCenteredEmpty) && catalogLoaded && !hasSessions" class="welcome">
          <h1>从一个群聊开始</h1>
          <p>配置对话模型，导入记录，试着找回一句原话。</p>
          <button type="button" class="welcome-start" data-testid="start-setup" @click="emit('open-admin-setup')">
            开始设置与导入 →
          </button>
        </div>
        <div v-else-if="!currentBuffer && scopeStore.weflowMode" class="welcome welcome-fallback" data-testid="weflow-start">
          <h1>查找微信群里的原话</h1>
          <p class="weflow-note">选择已导入的微信群，每次对话只查询一个群。</p>
          <button type="button" class="welcome-start" @click="switcher?.toggle()">选择微信群</button>
        </div>
        <div v-else-if="!currentBuffer" class="welcome welcome-fallback" data-testid="unselected-state">
          <h1>今天想了解什么？</h1>
          <button type="button" class="welcome-start" data-testid="welcome-start" @click="emit('select-scope', { kind: 'all' })">
            进入全部群聊
          </button>
        </div>
        <div v-else-if="isCenteredEmpty" class="welcome" data-testid="draft-state">
          <h1>今天想了解什么？</h1>
        </div>

        <template v-for="(item, index) in currentBuffer?.items ?? []" :key="item.id">
          <div v-if="item.role === 'user'" class="user-turn">
            <div class="user-bubble">
              <blockquote v-if="splitQuotedUserMessage(item.content).quote" class="user-quote-preview">
                {{ splitQuotedUserMessage(item.content).quote }}
              </blockquote>
              <div>{{ splitQuotedUserMessage(item.content).body }}</div>
            </div>
          </div>
          <AssistantTurn
            v-else
            :item="item"
            :conversation-id="currentBuffer?.conversationId ?? null"
            :question="precedingQuestion(currentBuffer?.items, index)"
            :active-source-turn-id="activeSourceTurnId"
            :can-follow-up="composerEnabled"
            @retry="emit('retry-turn', item.id)"
            @inspect-source="emit('inspect-source', $event)"
            @quote-followup="emit('quote-followup', $event)"
          />
        </template>
      </div>

      <div v-if="!following && !isCenteredEmpty" class="follow-tail">
        <button type="button" class="follow-tail-button" aria-label="回到最新消息" @click="scrollToBottom">↓ 回到最新</button>
      </div>
    </div>

    <slot name="composer" />
    <p v-if="scopeStore.weflowMode" class="weflow-note" data-testid="weflow-disclosure">
      提问时，所选群的相关消息会发送给当前模型。请只使用已获授权的记录。
    </p>

    <div v-if="isCenteredEmpty && hasSessions" class="empty-suggestions-wrap">
      <div class="suggestions">
        <button
          v-for="suggestion in suggestions"
          :key="suggestion.title"
          type="button"
          class="suggestion"
          @click="emit('fill-suggestion', suggestion.query)"
        >
          <span>{{ suggestion.title }}</span>
        </button>
      </div>
    </div>
  </main>
</template>
