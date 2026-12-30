import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { api } from '@/api/client'
import { errorMessage } from '@/api/http'
import type { ScopeRequest, SessionDTO } from '@/types/contracts'
import {
  compileNavigationScope,
  restoreNavigationScope,
  type SelectedSourceScope,
} from '@/utils/scope'

export const useScopeStore = defineStore('scope', () => {
  const sessions = ref<SessionDTO[]>([])
  const selectedSourceScope = ref<SelectedSourceScope>(null)
  const catalogLoading = ref(false)
  const catalogLoaded = ref(false)
  const catalogError = ref<string | null>(null)

  const weflowMode = computed(() => sessions.value.some(s => s.adapter === 'weflow_chatlab'))
  const scope = computed<ScopeRequest | null>(() => compileNavigationScope(selectedSourceScope.value))

  async function load(): Promise<void> {
    catalogLoading.value = true
    catalogError.value = null
    try {
      sessions.value = await api.sessions()
      catalogLoaded.value = true
    } catch (error) {
      catalogError.value = errorMessage(error)
    } finally {
      catalogLoading.value = false
    }
  }

  function select(selection: SelectedSourceScope): void {
    if (weflowMode.value && (selection?.kind !== 'session'
      || !sessions.value.some(s => s.session_id === selection.sessionId))) {
      selectedSourceScope.value = null
      return
    }
    selectedSourceScope.value = selection
  }

  function restoreFromConversationScope(conversationScope: ScopeRequest | null): SelectedSourceScope {
    const restored = restoreNavigationScope(conversationScope, sessions.value)
    select(restored)
    return selectedSourceScope.value
  }

  return {
    sessions,
    weflowMode,
    selectedSourceScope,
    catalogLoading,
    catalogLoaded,
    catalogError,
    scope,
    load,
    select,
    restoreFromConversationScope,
  }
})
