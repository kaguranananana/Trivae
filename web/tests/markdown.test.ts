import { describe, expect, it } from 'vitest'
import { isHttpUrl, renderMarkdown, splitQuotedUserMessage, splitSpeakerMentions, splitStableMarkdownBlocks, stripStreamingHandles } from '@/utils/markdown'

describe('renderMarkdown trusted URL contract', () => {
  it('renders only an exact trusted URL and keeps link attributes', () => {
    const trustedUrl = 'https://github.com/example/repo?tab=readme#overview'
    const html = renderMarkdown(
      `可信 ${trustedUrl}，扩展 ${trustedUrl}ABC，其他 https://github.com/example/repo-wrong。`,
      [trustedUrl],
    )

    expect((html.match(/<a\b/g) ?? []).length).toBe(1)
    expect(html).toContain(`href="${trustedUrl}"`)
    expect(html).toContain('target="_blank"')
    expect(html).toContain('rel="noopener noreferrer"')
    expect(html).toContain(`${trustedUrl}ABC`)
    expect(html).not.toContain(`href="${trustedUrl}ABC"`)
    expect(html).not.toContain('href="https://github.com/example/repo-wrong"')
  })

  it('checks explicit Markdown links and autolinks against the same exact set', () => {
    const trustedUrl = 'https://example.com/docs/%E4%B8%AD%E6%96%87?x=a%20b#readme'
    const html = renderMarkdown(
      `[可信](${trustedUrl}) [错误](https://example.com/docs/wrong) <${trustedUrl}>`,
      [trustedUrl],
    )

    expect((html.match(/<a\b/g) ?? []).length).toBe(2)
    expect(html).toContain(`href="${trustedUrl}"`)
    expect(html).not.toContain('href="https://example.com/docs/wrong"')
    expect(html).toContain('可信')
    expect(html).toContain('错误')
  })

  it('treats Chinese punctuation as a boundary while rejecting URL continuations', () => {
    const trustedUrl = 'https://example.com/resource'
    const html = renderMarkdown(
      `（${trustedUrl}），${trustedUrl}?next=1，以及 ${trustedUrl}ABC。`,
      [trustedUrl],
    )

    expect((html.match(/<a\b/g) ?? []).length).toBe(1)
    expect(html).toContain(`href="${trustedUrl}"`)
    expect(html).toContain(`${trustedUrl}?next=1`)
    expect(html).toContain(`${trustedUrl}ABC`)
  })

  it('preserves Markdown formatting and code text without creating links', () => {
    const trustedUrl = 'https://example.com/code'
    const html = renderMarkdown(
      `**说明** ${trustedUrl}\n\n\`${trustedUrl}\`\n\n\`\`\`text\n${trustedUrl}\n\`\`\``,
      [trustedUrl],
    )

    expect(html).toContain('<strong>说明</strong>')
    expect((html.match(/<a\b/g) ?? []).length).toBe(1)
    expect(html).toContain(`<code>${trustedUrl}</code>`)
    expect(html).toContain(`<pre><code class="language-text">${trustedUrl}\n</code></pre>`)
  })

  it('keeps HTML disabled and includes trusted URLs in the cache key', () => {
    const trustedUrl = 'https://example.com/cache-key'
    const text = `<b>raw</b> ${trustedUrl}`
    const trustedHtml = renderMarkdown(text, [trustedUrl])
    const untrustedHtml = renderMarkdown(text, [])

    expect(trustedHtml).toContain('&lt;b&gt;raw&lt;/b&gt;')
    expect(trustedHtml).toMatch(/<a\b/)
    expect(untrustedHtml).not.toMatch(/<a\b/)
  })

  it('splits completed markdown paragraphs stably without breaking fenced code blocks', () => {
    const mdText = '第一段已完成。\n\n```python\ndef foo():\n\n    return 1\n```\n\n正在生成的尾段'
    const { stable, tail } = splitStableMarkdownBlocks(mdText)
    expect(stable).toEqual(['第一段已完成。', '```python\ndef foo():\n\n    return 1\n```'])
    expect(tail).toBe('正在生成的尾段')
  })

  it('keeps multi-paragraph ordered lists in a single block during streaming', () => {
    const mdText = '1. 第一项\n\n   缩进续段\n\n2. 第二项\n\n尾段正文'
    const { stable, tail } = splitStableMarkdownBlocks(mdText)
    expect(stable).toEqual(['1. 第一项\n\n   缩进续段\n\n2. 第二项'])
    expect(tail).toBe('尾段正文')
    const html = renderMarkdown(stable[0]!)
    expect((html.match(/<ol>/g) ?? []).length).toBe(1)
  })

  it('renders all inline citations uniformly as superscript badges without dashed quote underlines', () => {
    const html = renderMarkdown('他说「更少花活」[[cite:1]]，详见总结[[cite:2]]。')
    expect(html).not.toContain('inline-quote-cite')
    expect((html.match(/inline-cite-badge/g) ?? []).length).toBe(2)
    expect(html).toContain('「更少花活」')
  })

  it('splits quoted follow-up user messages cleanly into quote and body', () => {
    expect(splitQuotedUserMessage('> 持久化底座\n\n帮我详细展开')).toEqual({
      quote: '持久化底座',
      body: '帮我详细展开',
    })
    expect(splitQuotedUserMessage('普通问题')).toEqual({
      quote: null,
      body: '普通问题',
    })
  })

  it('strips [wN-K] handles during streaming and rejects non-http URLs', () => {
    expect(stripStreamingHandles('官方文档见此 [w1-1]，并结合群聊 [m1-2, w2-1]。')).toBe('官方文档见此，并结合群聊。')
    expect(isHttpUrl('https://docs.python.org/3.13/')).toBe(true)
    expect(isHttpUrl('javascript:alert(1)')).toBe(false)
    expect(isHttpUrl('data:text/html,hi')).toBe(false)
  })

  it('highlights verified @speaker mentions as pills while ignoring emails, code, prefixes, and unknown handles', () => {
    const html = renderMarkdown(
      '@张三 实测可行，@Alice、同意；@Alice_dev、@张三丰、@Alice.com、dev@张三.com、`@张三` 与 @陌生人 不应高亮。',
      [],
      ['张三', 'Alice'],
    )
    expect((html.match(/class="speaker-mention"/g) ?? []).length).toBe(2)
    expect(html).toContain('<span class="speaker-mention" title="群成员">@张三</span>')
    expect(html).toContain('<span class="speaker-mention" title="群成员">@Alice</span>')
    expect(html).toContain('@Alice_dev')
    expect(html).toContain('@张三丰')
    expect(html).toContain('dev@张三.com')
    expect(html).toContain('<code>@张三</code>')
    expect(html).toContain('@陌生人')

    const digestSegs = splitSpeakerMentions(
      '@Alice_dev 和 @张三丰 和 `@Alice` 和 ```\n@张三\n``` 与 @Alice 分享',
      ['Alice', '张三'],
    )
    expect(digestSegs.filter((s) => s.isSpeaker).map((s) => s.text)).toEqual(['@Alice'])
  })
})
