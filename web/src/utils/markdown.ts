import MarkdownIt from 'markdown-it'
import type StateCore from 'markdown-it/lib/rules_core/state_core.mjs'
import type Token from 'markdown-it/lib/token.mjs'

interface MarkdownRenderEnvironment {
  trustedUrls?: readonly string[]
  trustedSpeakers?: readonly string[]
}

const md = new MarkdownIt({
  html: false,
  breaks: true,
  linkify: false,
  typographer: true,
})

const defaultLinkOpen = md.renderer.rules.link_open
md.renderer.rules.link_open = (tokens, index, options, environment, self) => {
  const token = tokens[index]
  if (token) {
    token.attrSet('target', '_blank')
    token.attrSet('rel', 'noopener noreferrer')
  }
  return defaultLinkOpen ? defaultLinkOpen(tokens, index, options, environment, self) : self.renderToken(tokens, index, options)
}

const MAX_CACHE_ENTRIES = 128
const cache = new Map<string, string>()
const INVALID_PERCENT_ESCAPE = /%(?![0-9A-Fa-f]{2})/
const ASCII_URL_CONTINUATION = /^[A-Za-z0-9/?#%&=:+~_@-]$/
const ASCII_WORD = /^[A-Za-z0-9]$/
const ASCII_PRE_AT = /^[A-Za-z0-9._-]$/
const SPEAKER_CONTINUATION_CHAR = /^[A-Za-z0-9_\-\u3400-\u4dbf\u4e00-\u9fff]$/

function normalizedTrustedSpeakers(input: readonly string[] | undefined): string[] {
  const unique = new Set<string>()
  for (const raw of input ?? []) {
    const cleaned = raw.trim()
    if (cleaned && cleaned !== '未知发言人') unique.add(cleaned)
  }
  return [...unique].sort((a, b) => b.length - a.length || a.localeCompare(b))
}

export function splitSpeakerMentions(
  text: string,
  speakers: readonly string[] | undefined,
): Array<{ text: string; isSpeaker: boolean }> {
  const ordered = normalizedTrustedSpeakers(speakers)
  if (!text || ordered.length === 0 || !text.includes('@')) {
    return text ? [{ text, isSpeaker: false }] : []
  }
  const segments: Array<{ text: string; isSpeaker: boolean }> = []
  let cursor = 0
  let plainStart = 0

  while (cursor < text.length) {
    const ch = text[cursor]
    if (ch === '`') {
      let tickEnd = cursor
      while (tickEnd < text.length && text[tickEnd] === '`') tickEnd += 1
      const delim = text.slice(cursor, tickEnd)
      const closeIdx = text.indexOf(delim, tickEnd)
      cursor = closeIdx >= 0 ? closeIdx + delim.length : tickEnd
      continue
    }
    if (ch !== '@') {
      cursor += 1
      continue
    }
    if (cursor > 0 && ASCII_PRE_AT.test(text[cursor - 1] ?? '')) {
      cursor += 1
      continue
    }
    let matched: string | null = null
    for (const name of ordered) {
      if (!text.startsWith(name, cursor + 1)) continue
      const end = cursor + 1 + name.length
      if (end < text.length) {
        const nextChar = text[end] ?? ''
        if (SPEAKER_CONTINUATION_CHAR.test(nextChar)) continue
        if (nextChar === '.' && end + 1 < text.length && ASCII_WORD.test(text[end + 1] ?? '')) continue
      }
      matched = name
      break
    }
    if (matched === null) {
      cursor += 1
      continue
    }
    if (cursor > plainStart) {
      segments.push({ text: text.slice(plainStart, cursor), isSpeaker: false })
    }
    const end = cursor + 1 + matched.length
    segments.push({ text: text.slice(cursor, end), isSpeaker: true })
    cursor = end
    plainStart = end
  }

  if (plainStart < text.length) {
    segments.push({ text: text.slice(plainStart), isSpeaker: false })
  }
  return segments
}

export function splitParagraphsWithSpeakers(
  text: string,
  speakers: readonly string[] | undefined,
): Array<Array<{ text: string; isSpeaker: boolean }>> {
  if (!text) return []
  const paragraphs: Array<Array<{ text: string; isSpeaker: boolean }>> = [[]]
  for (const seg of splitSpeakerMentions(text, speakers)) {
    if (seg.isSpeaker) {
      paragraphs[paragraphs.length - 1]!.push(seg)
      continue
    }
    const chunks = seg.text.split(/\n{2,}/)
    for (let i = 0; i < chunks.length; i += 1) {
      if (i > 0) paragraphs.push([])
      const chunk = chunks[i] ?? ''
      if (chunk) paragraphs[paragraphs.length - 1]!.push({ text: chunk, isSpeaker: false })
    }
  }
  return paragraphs.filter((para) => para.some((seg) => seg.isSpeaker || seg.text.trim().length > 0))
}

function createSpeakerMentionTokens(
  text: string,
  trustedSpeakers: readonly string[],
  tokenConstructor: StateCore['Token'],
): Token[] {
  const tokens: Token[] = []
  for (const segment of splitSpeakerMentions(text, trustedSpeakers)) {
    if (!segment.isSpeaker) {
      const plain = new tokenConstructor('text', '', 0)
      plain.content = segment.text
      tokens.push(plain)
      continue
    }
    const open = new tokenConstructor('speaker_mention_open', 'span', 1)
    open.attrSet('class', 'speaker-mention')
    open.attrSet('title', '群成员')
    const inner = new tokenConstructor('text', '', 0)
    inner.content = segment.text
    const close = new tokenConstructor('speaker_mention_close', 'span', -1)
    tokens.push(open, inner, close)
  }
  return tokens
}

export function isHttpUrl(value: string): boolean {
  if (!value || value.trim() !== value || INVALID_PERCENT_ESCAPE.test(value)) return false
  try {
    const parsed = new URL(value)
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && md.validateLink(value)
  } catch {
    return false
  }
}

function normalizedTrustedUrls(input: readonly string[] | undefined): string[] {
  const unique = new Set<string>()
  for (const value of input ?? []) {
    if (isHttpUrl(value)) unique.add(value)
  }
  return [...unique].sort()
}

function isContinuationAfter(text: string, end: number): boolean {
  const next = text[end]
  if (!next) return false
  if (ASCII_URL_CONTINUATION.test(next)) return true
  return next === '.' && ASCII_WORD.test(text[end + 1] ?? '')
}

function isContinuationBefore(text: string, start: number): boolean {
  const previous = text[start - 1]
  return previous !== undefined && ASCII_WORD.test(previous)
}

function findTrustedUrlAt(text: string, start: number, trustedUrls: readonly string[]): string | null {
  for (const url of trustedUrls) {
    if (!text.startsWith(url, start)) continue
    if (isContinuationBefore(text, start) || isContinuationAfter(text, start + url.length)) continue
    return url
  }
  return null
}

function createTrustedLinkTokens(
  url: string,
  tokenConstructor: StateCore['Token'],
): Token[] {
  const linkOpen = new tokenConstructor('link_open', 'a', 1)
  linkOpen.attrSet('href', url)
  const linkText = new tokenConstructor('text', '', 0)
  linkText.content = url
  const linkClose = new tokenConstructor('link_close', 'a', -1)
  return [linkOpen, linkText, linkClose]
}

function linkifyTrustedText(
  text: string,
  trustedUrls: readonly string[],
  tokenConstructor: StateCore['Token'],
): Token[] {
  const tokens: Token[] = []
  let cursor = 0

  while (cursor < text.length) {
    let matchStart = -1
    let matchUrl: string | null = null

    for (let candidateStart = cursor; candidateStart < text.length; candidateStart += 1) {
      const candidateUrl = findTrustedUrlAt(text, candidateStart, trustedUrls)
      if (candidateUrl !== null) {
        matchStart = candidateStart
        matchUrl = candidateUrl
        break
      }
    }

    if (matchStart < 0 || matchUrl === null) break

    if (matchStart > cursor) {
      const textToken = new tokenConstructor('text', '', 0)
      textToken.content = text.slice(cursor, matchStart)
      tokens.push(textToken)
    }
    tokens.push(...createTrustedLinkTokens(matchUrl, tokenConstructor))
    cursor = matchStart + matchUrl.length
  }

  if (cursor < text.length) {
    const textToken = new tokenConstructor('text', '', 0)
    textToken.content = text.slice(cursor)
    tokens.push(textToken)
  }
  return tokens
}

const INLINE_CITE_ONLY_RE = /\[\[cite:(\d+)\]\]/g
const STREAMING_HANDLE_RE = /[ \t]*(?:\[\s*(?:(?:来源|见)\s*[:：]?\s*)?[msw]\d+-\d+(?:\s*[,，、;；]\s*[msw]\d+-\d+)*\s*\]|\(\s*(?:(?:来源|见)\s*[:：]?\s*)?[msw]\d+-\d+(?:\s*[,，、;；]\s*[msw]\d+-\d+)*\s*\)|（\s*(?:(?:来源|见)\s*[:：]?\s*)?[msw]\d+-\d+(?:\s*[,，、;；]\s*[msw]\d+-\d+)*\s*）)/g

export function splitQuotedUserMessage(content: string): { quote: string | null; body: string } {
  if (!content.startsWith('> ')) return { quote: null, body: content }
  const lines = content.split('\n')
  const quoteLines: string[] = []
  let idx = 0
  while (idx < lines.length && (lines[idx] ?? '').startsWith('> ')) {
    quoteLines.push((lines[idx] ?? '').slice(2))
    idx += 1
  }
  while (idx < lines.length && (lines[idx] ?? '').trim() === '') idx += 1
  const body = lines.slice(idx).join('\n').trim()
  const quote = quoteLines.join('\n').trim()
  if (!quote || !body) return { quote: null, body: content }
  return { quote, body }
}

export function stripInlineCitations(text: string): string {
  return text.replace(INLINE_CITE_ONLY_RE, '')
}

export function formatInlineCitationsForCopy(text: string): string {
  return text.replace(INLINE_CITE_ONLY_RE, '[$1]')
}

export function stripStreamingHandles(text: string): string {
  return text.replace(STREAMING_HANDLE_RE, '')
}

export function extractInlineCitationIndices(text: string): Set<number> {
  const indices = new Set<number>()
  for (const match of text.matchAll(INLINE_CITE_ONLY_RE)) {
    const value = Number(match[1])
    if (Number.isInteger(value) && value > 0) indices.add(value)
  }
  return indices
}

function createInlineCitationTokens(
  text: string,
  tokenConstructor: StateCore['Token'],
): Token[] {
  if (!text.includes('[[cite:')) {
    const plain = new tokenConstructor('text', '', 0)
    plain.content = text
    return [plain]
  }
  const tokens: Token[] = []
  let cursor = 0
  INLINE_CITE_ONLY_RE.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = INLINE_CITE_ONLY_RE.exec(text)) !== null) {
    if (match.index > cursor) {
      const before = new tokenConstructor('text', '', 0)
      before.content = text.slice(cursor, match.index)
      tokens.push(before)
    }
    const badgeCite = match[1]
    if (badgeCite) {
      const open = new tokenConstructor('inline_cite_badge_open', 'button', 1)
      open.attrSet('type', 'button')
      open.attrSet('class', 'inline-cite-badge')
      open.attrSet('data-cite-index', badgeCite)
      open.attrSet('aria-label', `查看来源 ${badgeCite}`)
      open.attrSet('title', `点击查看来源 [${badgeCite}]`)
      const inner = new tokenConstructor('text', '', 0)
      inner.content = badgeCite
      const close = new tokenConstructor('inline_cite_badge_close', 'button', -1)
      tokens.push(open, inner, close)
    }
    cursor = match.index + match[0].length
  }
  if (cursor < text.length) {
    const after = new tokenConstructor('text', '', 0)
    after.content = text.slice(cursor)
    tokens.push(after)
  }
  return tokens
}

function transformInlineTokens(
  children: Token[],
  trustedUrls: readonly string[],
  trustedSpeakers: readonly string[],
  tokenConstructor: StateCore['Token'],
): Token[] {
  const trustedSet = new Set(trustedUrls)
  const transformed: Token[] = []
  const linkStack: boolean[] = []

  const pushTextWithSpeakers = (rawText: string) => {
    if (trustedSpeakers.length > 0 && rawText.includes('@')) {
      transformed.push(...createSpeakerMentionTokens(rawText, trustedSpeakers, tokenConstructor))
    } else {
      const t = new tokenConstructor('text', '', 0)
      t.content = rawText
      transformed.push(t)
    }
  }

  for (const token of children) {
    if (token.type === 'link_open') {
      // 显式 Markdown link 的 href 也必须是 snapshot 中完全相同的 canonical URL。
      const href = token.attrGet('href')
      const trusted = href !== null && trustedSet.has(href)
      linkStack.push(trusted)
      // 不可信链接只移除 wrapper，保留其 label 和其他 Markdown children。
      if (trusted) transformed.push(token)
      continue
    }

    if (token.type === 'link_close') {
      // 与对应 link_open 对称处理，避免留下半个 HTML anchor。
      if (linkStack.pop()) transformed.push(token)
      continue
    }

    if (linkStack.length > 0) {
      // 显式链接内部不再次自动 linkify，避免改变 label 的原始 Markdown 语义。
      transformed.push(token)
      continue
    }

    if (token.type !== 'text' || token.content.length === 0) {
      // code、fence、image 和其他 token 不进入正文 URL、发言人与行内引用自动匹配。
      transformed.push(token)
      continue
    }

    for (const urlToken of linkifyTrustedText(token.content, trustedUrls, tokenConstructor)) {
      if (urlToken.type !== 'text') {
        transformed.push(urlToken)
        continue
      }
      if (urlToken.content.includes('[[cite:')) {
        for (const citeToken of createInlineCitationTokens(urlToken.content, tokenConstructor)) {
          if (citeToken.type === 'text') pushTextWithSpeakers(citeToken.content)
          else transformed.push(citeToken)
        }
      } else {
        pushTextWithSpeakers(urlToken.content)
      }
    }
  }

  return transformed
}

md.core.ruler.after('inline', 'trusted-links', (state) => {
  // trusted URL 与 trustedSpeakers 由 AssistantTurn 从已核验 SourceItem 传入，renderer 不猜测外部实体。
  const environment = state.env as MarkdownRenderEnvironment | undefined
  const trustedUrls = normalizedTrustedUrls(environment?.trustedUrls)
  const trustedSpeakers = normalizedTrustedSpeakers(environment?.trustedSpeakers)
  const matchingTrustedUrls = [...trustedUrls].sort(
    (left, right) => right.length - left.length || left.localeCompare(right),
  )
  // 只有 inline token 的 children 是可渲染的 Markdown 正文，代码块等 self-closing token 会被跳过。
  for (const token of state.tokens) {
    if (token.type === 'inline' && token.children) {
      token.children = transformInlineTokens(token.children, matchingTrustedUrls, trustedSpeakers, state.Token)
    }
  }
})

/**
 * 将流式 Markdown 拆分为已闭合段落（stable）与正在生长的尾段（tail）。
 * 已闭合段落可命中 LRU 缓存且保持 DOM 节点不重建，避免 O(L²) 全量重解析与划词选区丢失。
 */
export function splitStableMarkdownBlocks(text: string): { stable: string[]; tail: string } {
  if (!text) return { stable: [], tail: '' }
  const lines = text.split('\n')
  const stable: string[] = []
  let chunk: string[] = []
  let fenceChar: string | null = null
  let fenceLength = 0

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? ''
    const trimmed = line.trimStart()
    const fenceMatch = /^(`{3,}|~{3,})/.exec(trimmed)
    if (fenceMatch) {
      const marker = fenceMatch[1]!
      if (fenceChar === null) {
        fenceChar = marker[0]!
        fenceLength = marker.length
      } else if (marker[0] === fenceChar && marker.length >= fenceLength && trimmed.slice(marker.length).trim() === '') {
        fenceChar = null
        fenceLength = 0
      }
    }
    if (fenceChar === null && trimmed === '' && chunk.length > 0 && i < lines.length - 1) {
      let nextIdx = i + 1
      while (nextIdx < lines.length && (lines[nextIdx] ?? '').trim() === '') nextIdx += 1
      const nextLine = lines[nextIdx] ?? ''
      const continuesListOrIndent =
        nextIdx < lines.length &&
        (/^(?: {2,}|\t)/.test(nextLine) || /^\s*(?:\d+[.)]|[-*+])\s/.test(nextLine))
      if (!continuesListOrIndent) {
        stable.push(chunk.join('\n'))
        chunk = []
        continue
      }
    }
    chunk.push(line)
  }
  return { stable, tail: chunk.join('\n') }
}

export function renderMarkdown(
  text: string,
  trustedUrls: readonly string[] = [],
  trustedSpeakers: readonly string[] = [],
): string {
  if (!text) return ''

  const normalizedUrls = normalizedTrustedUrls(trustedUrls)
  const normalizedSpeakers = normalizedTrustedSpeakers(trustedSpeakers)
  const cacheKey = JSON.stringify([text, normalizedUrls, normalizedSpeakers])
  const cached = cache.get(cacheKey)
  if (cached !== undefined) {
    cache.delete(cacheKey)
    cache.set(cacheKey, cached)
    return cached
  }

  const rendered = md.render(text, { trustedUrls: normalizedUrls, trustedSpeakers: normalizedSpeakers })
  cache.set(cacheKey, rendered)
  if (cache.size > MAX_CACHE_ENTRIES) {
    const oldest = cache.keys().next().value ?? null
    if (oldest !== null) cache.delete(oldest)
  }
  return rendered
}
