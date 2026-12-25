import { nextTick, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'

export function useFollowTail(container: Ref<HTMLElement | null>, view?: Ref<object | null>) {
  const positions = new WeakMap<object, { top: number; following: boolean }>()
  let switching = false
  const following = ref(true)

  function onScroll(): void {
    const element = container.value
    if (!element || switching) return
    const distance = element.scrollHeight - element.scrollTop - element.clientHeight
    following.value = distance < 40
  }

  function scrollToBottom(): void {
    const element = container.value
    if (!element) return
    element.scrollTop = element.scrollHeight
    following.value = true
  }

  function onContentMutated(): void {
    if (!following.value || switching) return
    const element = container.value
    if (!element) return
    element.scrollTop = element.scrollHeight
  }

  if (view) watch(view, async (current, previous) => {
    const element = container.value
    if (!element) return
    if (previous) positions.set(previous, { top: element.scrollTop, following: following.value })
    switching = true
    await nextTick()
    if (view.value !== current) return
    const saved = current ? positions.get(current) : undefined
    following.value = saved?.following ?? true
    element.scrollTop = saved && !saved.following ? saved.top : element.scrollHeight
    switching = false
  })

  function onWheel(event: WheelEvent): void {
    if (event.deltaY < 0) following.value = false
  }

  onMounted(() => {
    container.value?.addEventListener('scroll', onScroll, { passive: true })
    container.value?.addEventListener('wheel', onWheel, { passive: true })
  })

  onBeforeUnmount(() => {
    container.value?.removeEventListener('scroll', onScroll)
    container.value?.removeEventListener('wheel', onWheel)
  })

  return { following, scrollToBottom, onContentMutated }
}
