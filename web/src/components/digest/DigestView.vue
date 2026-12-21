<script setup lang="ts">
/**
 * 每日精选日报前台视图：按日期浏览各群高价值项目、实操经验与面经，
 * 置顶展示原始资源链接，支持一键展开原话与顺着话题继续问 Trivae。
 */
import { computed, onMounted, ref } from 'vue'
import { useEventListener } from '@vueuse/core'
import { api } from '@/api/client'
import type { DigestDetailDTO, DigestSummaryDTO, DigestTopicItemDTO } from '@/types/contracts'
import { isDigestUrl, readDigestIdFromUrl, writeDigestUrl } from '@/utils/url'
import { splitParagraphsWithSpeakers, splitSpeakerMentions } from '@/utils/markdown'

const emit = defineEmits<{
  exit: []
  ask: [payload: { sessionId: string | null; prompt: string }]
}>()

const summaries = ref<DigestSummaryDTO[]>([])
const loadingList = ref(false)
const listError = ref('')
const selectedRunId = ref<string | null>(readDigestIdFromUrl())
const detail = ref<DigestDetailDTO | null>(null)
const loadingDetail = ref(false)
const detailError = ref('')

const activeCategory = ref<string>('all')
const searchQuery = ref('')

const categoryOptions = [
  { id: 'all', label: '全部' },
  { id: 'tools', label: '项目与资料' },
  { id: 'practice', label: '实操与踩坑' },
  { id: 'career', label: '招聘与面试' },
  { id: 'discussion', label: '方法讨论' },
]

const filteredItems = computed<DigestTopicItemDTO[]>(() => {
  const items = detail.value?.items ?? []
  const term = searchQuery.value.trim().toLocaleLowerCase()
  return items.filter((item) => {
    if (activeCategory.value !== 'all' && item.category !== activeCategory.value) return false
    if (!term) return true
    const haystack = [
      item.title,
      item.summary,
      item.why_it_matters,
      item.action,
      ...item.groups,
      ...(item.speakers ?? []),
      ...item.urls,
    ]
      .join(' ')
      .toLocaleLowerCase()
    return haystack.includes(term)
  })
})

let detailSeq = 0

async function loadList(): Promise<void> {
  loadingList.value = true
  listError.value = ''
  try {
    const res = await api.digests()
    summaries.value = res.items
    const preferred =
      res.items.find((entry) => entry.run_id === selectedRunId.value)?.run_id ?? res.items[0]?.run_id ?? null
    if (preferred) {
      await selectRun(preferred, { replaceUrl: true })
    } else {
      selectedRunId.value = null
      detail.value = null
    }
  } catch (err) {
    listError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingList.value = false
  }
}

async function selectRun(runId: string, options?: { replaceUrl?: boolean; skipUrlWrite?: boolean }): Promise<void> {
  const seq = ++detailSeq
  selectedRunId.value = runId
  if (!options?.skipUrlWrite) {
    writeDigestUrl(runId, { replace: Boolean(options?.replaceUrl) })
  }
  loadingDetail.value = true
  detailError.value = ''
  try {
    const data = await api.digestDetail(runId)
    if (seq !== detailSeq) return
    detail.value = data
    activeCategory.value = 'all'
  } catch (err) {
    if (seq !== detailSeq) return
    detail.value = null
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (seq === detailSeq) loadingDetail.value = false
  }
}

function statusLabel(status: string): string {
  return (
    ({
      sent: '已推送邮件',
      ready: '已生成',
      preview: '样稿',
      send_not_submitted: '待发送',
      send_failed: '发送失败',
    } as Record<string, string>)[status] ?? status
  )
}

function itemSpeakersOf(item: DigestTopicItemDTO): string[] {
  if (item.speakers && item.speakers.length > 0) return item.speakers
  const seen = new Set<string>()
  for (const src of item.sources) {
    const name = src.speaker?.trim()
    if (name && name !== '未知发言人') seen.add(name)
  }
  return [...seen]
}

function askFollowUp(item: DigestTopicItemDTO): void {
  const sessionId = item.session_ids[0] ?? null
  const linkHint = item.urls[0] ? `（相关链接：${item.urls[0]}）` : ''
  const prompt = `关于日报里的「${item.title}」${linkHint}，帮我结合群聊原讨论和最新公网资料再深入展开讲讲，顺便说明有没有最新进展或避坑点。`
  emit('ask', { sessionId, prompt })
}

useEventListener(window, 'popstate', () => {
  if (!isDigestUrl()) return
  const fromUrl = readDigestIdFromUrl()
  const target =
    (fromUrl && summaries.value.some((entry) => entry.run_id === fromUrl) ? fromUrl : null) ??
    summaries.value[0]?.run_id ??
    null
  if (target && target !== selectedRunId.value) {
    void selectRun(target, { skipUrlWrite: true })
  }
})

onMounted(() => {
  void loadList()
})
</script>

<template>
  <div class="digest-shell" data-testid="digest-view">
    <header class="digest-topbar">
      <button type="button" class="digest-back-btn" data-testid="digest-back-btn" @click="emit('exit')">
        ← 返回对话
      </button>
      <div class="digest-brand">
        <h1>每日精选日报</h1>
        <span class="digest-tagline">优先筛选项目链接、实操踩坑与面经，跳过闲聊流水账</span>
      </div>
      <button type="button" class="digest-refresh-btn" :disabled="loadingList" @click="loadList">
        {{ loadingList ? '刷新中…' : '刷新' }}
      </button>
    </header>

    <div v-if="listError" class="digest-banner error" role="alert">{{ listError }}</div>

    <div v-if="!loadingList && !summaries.length" class="digest-empty-stage" data-testid="digest-empty">
      <h2>还没有已生成的日报</h2>
      <p>
        云端每日精选日报会在设定时间自动整理新增群聊并推送到你的邮箱，也可以在终端运行
        <code>trivae digest preview</code> 立即生成一期预览。
      </p>
      <button type="button" class="welcome-start" @click="emit('exit')">先去对话里检索群聊</button>
    </div>

    <div v-else class="digest-layout">
      <aside class="digest-sidebar" aria-label="历史日报期数">
        <div class="digest-sidebar-head">往期日报（{{ summaries.length }}）</div>
        <div class="digest-run-list" data-testid="digest-run-list">
          <button
            v-for="entry in summaries"
            :key="entry.run_id"
            type="button"
            class="digest-run-item"
            :class="{ active: selectedRunId === entry.run_id }"
            :data-testid="`digest-run-${entry.run_id}`"
            @click="selectRun(entry.run_id)"
          >
            <div class="digest-run-top">
              <strong>{{ entry.day }}</strong>
              <span class="digest-status-pill" :class="entry.status === 'sent' ? 'is-sent' : ''">
                {{ statusLabel(entry.status) }}
              </span>
            </div>
            <div class="digest-run-meta">
              <span>{{ entry.item_count }} 个精选话题</span>
              <span>·</span>
              <span>{{ entry.group_count }} 群</span>
            </div>
            <p v-if="entry.preview_titles.length" class="digest-run-preview">
              {{ entry.preview_titles.join(' / ') }}
            </p>
          </button>
        </div>
      </aside>

      <main class="digest-main">
        <div v-if="loadingDetail" class="digest-loading" role="status">正在加载日报内容…</div>
        <div v-else-if="detailError" class="digest-banner error" role="alert">{{ detailError }}</div>

        <template v-else-if="detail">
          <div class="digest-detail-head">
            <div>
              <div class="digest-meta-row">
                <span class="digest-day-badge">{{ detail.day }}</span>
                <span>读取 {{ detail.root_message_count }} 条消息 · 覆盖 {{ detail.group_count }} 个群</span>
                <span v-if="detail.sent_at">· 邮件已推送</span>
              </div>
              <p v-if="detail.window_start && detail.window_end" class="digest-window-hint">
                时间范围：{{ detail.window_start.replace('T', ' ').replace('+08:00', '') }} 至
                {{ detail.window_end.replace('T', ' ').replace('+08:00', '') }}（北京时间）
              </p>
            </div>
          </div>

          <div class="digest-filter-bar">
            <input
              v-model="searchQuery"
              type="search"
              class="digest-search-input"
              placeholder="在当期日报里搜标题、群名或链接…"
              aria-label="筛选日报话题"
            />
            <div class="digest-category-pills" role="tablist" aria-label="按分类筛选">
              <button
                v-for="cat in categoryOptions"
                :key="cat.id"
                type="button"
                role="tab"
                class="digest-cat-pill"
                :class="{ active: activeCategory === cat.id }"
                :aria-selected="activeCategory === cat.id"
                @click="activeCategory = cat.id"
              >
                {{ cat.label }}
              </button>
            </div>
          </div>

          <p v-if="!filteredItems.length" class="digest-no-match">
            {{ detail.items.length ? '当前筛选条件下没有匹配的话题。' : '本期没有达到精选标准的干货话题（已自动跳过普通闲聊）。' }}
          </p>

          <div v-else class="digest-cards" data-testid="digest-cards">
            <article
              v-for="item in filteredItems"
              :key="item.index"
              class="digest-card"
              :data-testid="`digest-card-${item.index}`"
            >
              <div class="digest-card-meta">
                <span class="digest-cat-tag">{{ item.category_label }}</span>
                <span v-for="group in item.groups" :key="group" class="digest-group-tag">{{ group }}</span>
                <span
                  v-for="spk in itemSpeakersOf(item)"
                  :key="spk"
                  class="digest-speaker-tag"
                  title="相关发言群友"
                >
                  @{{ spk }}
                </span>
              </div>

              <h2 class="digest-card-title">{{ item.title }}</h2>

              <div v-if="item.urls.length" class="digest-links-box">
                <div class="digest-links-title">相关资源链接</div>
                <ul>
                  <li v-for="url in item.urls" :key="url">
                    <a :href="url" target="_blank" rel="noopener noreferrer">{{ url }} ↗</a>
                  </li>
                </ul>
              </div>

              <div class="digest-card-body">
                <p v-for="(paraSegs, pIdx) in splitParagraphsWithSpeakers(item.summary, itemSpeakersOf(item))" :key="pIdx">
                  <template v-for="(seg, sIdx) in paraSegs" :key="sIdx">
                    <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </p>
              </div>

              <div v-if="item.why_it_matters || item.action" class="digest-takeaways">
                <p v-if="item.why_it_matters">
                  <strong>能获得什么：</strong>
                  <template v-for="(seg, sIdx) in splitSpeakerMentions(item.why_it_matters, itemSpeakersOf(item))" :key="sIdx">
                    <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </p>
                <p v-if="item.action">
                  <strong>具体用法：</strong>
                  <template v-for="(seg, sIdx) in splitSpeakerMentions(item.action, itemSpeakersOf(item))" :key="sIdx">
                    <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
                    <template v-else>{{ seg.text }}</template>
                  </template>
                </p>
              </div>

              <details v-if="item.sources.length" class="digest-sources-details">
                <summary>展开原始发言（{{ item.sources.length }} 条引用）</summary>
                <div class="digest-quotes-list">
                  <blockquote v-for="src in item.sources" :key="src.id" class="digest-quote-item">
                    <div class="digest-quote-meta">
                      <span>{{ src.group }}</span>
                      <span>·</span>
                      <span>{{ src.time }}</span>
                      <span>·</span>
                      <span class="digest-quote-speaker" title="群成员">@{{ src.speaker }}</span>
                      <span v-if="src.context_only">（前情）</span>
                    </div>
                    <p>{{ src.quote }}</p>
                  </blockquote>
                </div>
              </details>

              <div class="digest-card-footer">
                <button
                  type="button"
                  class="digest-ask-btn"
                  :data-testid="`digest-ask-${item.index}`"
                  @click="askFollowUp(item)"
                >
                  顺着这条继续问 Trivae →
                </button>
              </div>
            </article>
          </div>
        </template>
      </main>
    </div>
  </div>
</template>
