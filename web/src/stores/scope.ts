import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { api } from '@/api/client'
import type { ScopeRequest, SessionDTO } from '@/types/contracts'
import {
  compileNavigationScope,
  describeScope,
  restoreNavigationScope,
  type SelectedSourceScope,
} from '@/utils/scope'

export const useScopeStore = defineStore('scope', () => {
  const sessions = ref<SessionDTO[]>([])
  const selectedSourceScope = ref<SelectedSourceScope>(null)
  const catalogLoading = ref(false)
  const catalogLoaded = ref(false)
  const catalogError = ref<string | null>(null)

  const scope = computed<ScopeRequest | null>(() => compileNavigationScope(selectedSourceScope.value))

  const scopeDisplay = computed(() => describeScope(scope.value, sessions.value))

  async function load(): Promise<void> {
    catalogLoading.value = true
    catalogError.value = null
    try {
      sessions.value = await api.sessions()
      catalogLoaded.value = true
    } catch (error) {
      catalogError.value = error instanceof Error ? error.message : String(error)
    } finally {
      catalogLoading.value = false
    }
  }

  function select(selection: SelectedSourceScope): void {
    selectedSourceScope.value = selection
  }

  function restoreFromConversationScope(conversationScope: ScopeRequest | null): SelectedSourceScope {
    const restored = restoreNavigationScope(conversationScope, sessions.value)
    selectedSourceScope.value = restored
    return restored
  }

  return {
    sessions,
    selectedSourceScope,
    catalogLoading,
    catalogLoaded,
    catalogError,
    scope,
    scopeDisplay,
    load,
    select,
    restoreFromConversationScope,
  }
})
