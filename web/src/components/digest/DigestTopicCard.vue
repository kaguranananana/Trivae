<script setup lang="ts">
import { computed } from 'vue'
import type { DigestTopicItemDTO } from '@/types/contracts'
import { splitParagraphsWithSpeakers, splitSpeakerMentions } from '@/utils/markdown'

const props = defineProps<{
  item: DigestTopicItemDTO
}>()

const emit = defineEmits<{
  ask: [item: DigestTopicItemDTO]
}>()

const speakers = computed(() => {
  if (props.item.speakers && props.item.speakers.length > 0) return props.item.speakers
  const seen = new Set<string>()
  for (const src of props.item.sources) {
    const name = src.speaker?.trim()
    if (name && name !== '未知发言人') seen.add(name)
  }
  return [...seen]
})

const summaryParagraphs = computed(() => splitParagraphsWithSpeakers(props.item.summary, speakers.value))

const takeaways = computed(() => {
  const rows: Array<{ key: string; label: string; segments: ReturnType<typeof splitSpeakerMentions> }> = []
  if (props.item.why_it_matters) {
    rows.push({
      key: 'why',
      label: '能获得什么：',
      segments: splitSpeakerMentions(props.item.why_it_matters, speakers.value),
    })
  }
  if (props.item.action) {
    rows.push({
      key: 'action',
      label: '具体用法：',
      segments: splitSpeakerMentions(props.item.action, speakers.value),
    })
  }
  return rows
})
</script>

<template>
  <article class="digest-card" :data-testid="`digest-card-${item.index}`">
    <div class="digest-card-meta">
      <span v-if="item.is_priority" class="digest-priority-tag">★ 重点关注</span>
      <span v-if="item.merged" class="digest-merged-tag">汇总速递</span>
      <span class="digest-cat-tag">{{ item.category_label }}</span>
      <span v-for="group in item.groups" :key="group" class="digest-group-tag">{{ group }}</span>
      <span v-for="spk in speakers" :key="spk" class="digest-speaker-tag" title="相关发言群友">@{{ spk }}</span>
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
      <p v-for="(paraSegs, pIdx) in summaryParagraphs" :key="pIdx">
        <template v-for="(seg, sIdx) in paraSegs" :key="sIdx">
          <span v-if="seg.isSpeaker" class="speaker-mention" title="群成员">{{ seg.text }}</span>
          <template v-else>{{ seg.text }}</template>
        </template>
      </p>
    </div>

    <div v-if="takeaways.length" class="digest-takeaways">
      <p v-for="row in takeaways" :key="row.key">
        <strong>{{ row.label }}</strong>
        <template v-for="(seg, sIdx) in row.segments" :key="sIdx">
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
      <button type="button" class="digest-ask-btn" :data-testid="`digest-ask-${item.index}`" @click="emit('ask', item)">
        顺着这条继续问 Trivae →
      </button>
    </div>
  </article>
</template>
