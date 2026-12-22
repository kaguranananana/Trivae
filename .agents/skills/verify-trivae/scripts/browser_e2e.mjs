/**
 * Real Chrome -> built Vue UI -> localhost FastAPI -> production Application query
 * -> deterministic SDK model -> SQLite -> citation, source drilldown, Trace & multi-viewport screenshots.
 * All browser traffic must stay on the isolated localhost test server.
 */
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, resolve, join } from 'node:path'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'

const SCOPE_ORDER = ['chat', 'admin-overview', 'admin-models', 'admin-groups', 'admin-traces']
const SCOPE_ALIASES = {
  all: SCOPE_ORDER,
  admin: ['admin-overview', 'admin-models', 'admin-groups', 'admin-traces'],
}
const VALID_SCOPE_NAMES = ['all', 'chat', 'admin', 'admin-overview', 'admin-models', 'admin-groups', 'admin-traces']

function resolveScopes(rawSpec, negativeControl) {
  const tokens = rawSpec
    ? rawSpec.split(',').map(part => part.trim())
    : (negativeControl ? ['chat'] : ['all'])
  if (tokens.some(token => !token)) {
    throw new Error(`Empty scope in --only "${rawSpec}". Valid scopes: ${VALID_SCOPE_NAMES.join(', ')}`)
  }
  const picked = new Set()
  for (const token of tokens) {
    if (token in SCOPE_ALIASES) {
      for (const name of SCOPE_ALIASES[token]) picked.add(name)
    } else if (SCOPE_ORDER.includes(token)) {
      picked.add(token)
    } else {
      throw new Error(`Unknown scope "${token}". Valid scopes: ${VALID_SCOPE_NAMES.join(', ')}`)
    }
  }
  const ordered = SCOPE_ORDER.filter(name => picked.has(name))
  if (negativeControl && !picked.has('chat')) {
    throw new Error("--negative-control requires the 'chat' scope")
  }
  return ordered
}

function parseOptionArgs(args) {
  let rawOnly = ''
  let negativeControl = false
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i]
    if (arg === '--only') {
      if (i + 1 >= args.length || !args[i + 1]) throw new Error('Missing value for --only')
      rawOnly = rawOnly ? `${rawOnly},${args[i + 1]}` : args[i + 1]
      i += 1
    } else if (arg.startsWith('--only=')) {
      const value = arg.slice('--only='.length)
      if (!value) throw new Error('Missing value for --only')
      rawOnly = rawOnly ? `${rawOnly},${value}` : value
    } else if (arg === '--negative-control') {
      negativeControl = true
    } else {
      throw new Error(`Unknown option: ${arg}`)
    }
  }
  return { rawOnly, negativeControl }
}

if (process.argv[2] === '--resolve-scopes') {
  try {
    const { rawOnly, negativeControl } = parseOptionArgs(process.argv.slice(3))
    const resolved = resolveScopes(rawOnly, negativeControl)
    console.log(resolved.join(','))
    process.exit(0)
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error))
    process.exit(2)
  }
}

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../../../../')
const require = createRequire(pathToFileURL(join(root, 'web/package.json')))
const { chromium } = require('playwright-core')

const [baseUrl, evidenceDir, chromePath, ...extraArgs] = process.argv.slice(2)
assert(baseUrl && evidenceDir && chromePath, 'Usage: browser_e2e.mjs BASE_URL EVIDENCE_DIR CHROME_PATH [--only SCOPES] [--negative-control]')
assert.match(baseUrl, /^http:\/\/127\.0\.0\.1:\d+$/, 'Only local fixture server is permitted')
assert(existsSync(chromePath), 'Chrome executable is unavailable')
let selectedList
try {
  const { rawOnly, negativeControl } = parseOptionArgs(extraArgs)
  selectedList = resolveScopes(rawOnly, negativeControl)
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error))
  process.exit(2)
}
const selectedScopes = new Set(selectedList)
mkdirSync(evidenceDir, { recursive: true })

const events = []
const screenshots = []
let browser
let page

async function capture(name) {
  const filePath = join(evidenceDir, name)
  await page.screenshot({ path: filePath, fullPage: true })
  screenshots.push(filePath)
}

async function assertNoHorizontalOverflow(label) {
  const { scrollWidth, innerWidth } = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }))
  assert(
    scrollWidth <= innerWidth + 1,
    `Horizontal overflow detected in ${label}: scrollWidth=${scrollWidth} > innerWidth=${innerWidth}`,
  )
}

try {
  browser = await chromium.launch({ headless: true, executablePath: chromePath, args: ['--no-first-run'] })
  const context = await browser.newContext({ viewport: { width: 1280, height: 850 }, serviceWorkers: 'block' })
  // Local smoke must not fetch external fonts, analytics, or network resources.
  await context.route('**/*', route => {
    if (new URL(route.request().url()).origin !== baseUrl) return route.abort('blockedbyclient')
    return route.continue()
  })
  page = await context.newPage()
  page.on('pageerror', e => events.push({ type: 'pageerror', message: String(e) }))
  page.on('console', m => { if (m.type() === 'error') events.push({ type: 'console-error', message: m.text() }) })
  page.on('response', r => {
    if (r.url().startsWith(baseUrl + '/api/')) events.push({ type: 'response', url: new URL(r.url()).pathname, status: r.status() })
  })

  async function openAdminTab(tab) {
    await page.setViewportSize({ width: 1280, height: 850 })
    if (page.url().startsWith(baseUrl + '/admin')) {
      await page.getByTestId(`admin-nav-${tab}`).click()
    } else {
      const target = tab === 'overview' ? `${baseUrl}/admin` : `${baseUrl}/admin?tab=${tab}`
      await page.goto(target, { waitUntil: 'networkidle', timeout: 25000 })
    }
    await page.getByTestId(`admin-tab-${tab}`).waitFor({ timeout: 10000 })
  }

  async function seedTraceViaApi() {
    const res = await context.request.post(`${baseUrl}/api/query/stream`, {
      data: {
        query: '这个项目有没有实际使用反馈？',
        scope: { mode: 'sessions', session_ids: ['qq:100'] },
      },
    })
    assert.equal(res.status(), 200, 'Seed query for admin-traces must succeed')
    const lines = (await res.text()).split('\n').map(line => line.trim()).filter(Boolean)
    assert(lines.length > 0, 'Seed query stream must emit NDJSON events')
    const end = JSON.parse(lines[lines.length - 1])
    assert.equal(end.type, 'stream.end', 'Seed query stream must end with stream.end')
    assert.equal(end.status, 'completed', 'Seed query must complete cleanly')
    assert(end.trace_id, 'Seed query must persist a trace_id')
  }

  if (selectedScopes.has('chat')) {
    // 1. Desktop initial scope selection via header scope popover & system status popover check
    await page.goto(baseUrl, { waitUntil: 'networkidle', timeout: 25000 })
    await page.getByTestId('current-scope').click()
    await page.getByRole('searchbox', { name: '搜索聊天范围' }).fill('100')
    await page.getByTestId('scope-session-qq:100').click()
    await page.getByTestId('current-scope').getByText('回复实验').waitFor()
    await assertNoHorizontalOverflow('desktop-empty-scope')
    await capture('01-empty-scope.png')
    await page.getByTestId('system-status-trigger').click()
    await page.getByTestId('system-status-popover').waitFor({ timeout: 5000 })
    await assertNoHorizontalOverflow('desktop-status-popover')
    await capture('01b-status-popover.png')
    await page.keyboard.press('Escape')
    await page.getByTestId('system-status-popover').waitFor({ state: 'hidden' })

    // 2. Desktop query & answer render
    await page.getByRole('textbox', { name: '输入问题' }).fill('这个项目有没有实际使用反馈？')
    await page.getByRole('button', { name: '发送问题' }).click()
    const answer = page.locator('article.assistant-turn')
    await answer.waitFor({ timeout: 25000 })
    await answer.getByRole('button', { name: /来源 · 1/ }).waitFor({ timeout: 10000 })
    assert.match(await answer.innerText(), /有人实际用过并推荐这个项目/)
    await assertNoHorizontalOverflow('desktop-answer')
    await capture('02-answer-desktop.png')

    // 3. Desktop split-pane source viewer & non-overlap check
    await answer.getByRole('button', { name: /来源 · 1/ }).click()
    const sourcePane = page.getByRole('complementary', { name: '回答的消息来源' })
    await sourcePane.waitFor({ timeout: 10000 })
    await sourcePane.locator('[data-source-content]').getByText('实际用过，值得推荐').waitFor({ timeout: 12000 })
    assert.equal((await sourcePane.locator('[data-source-content]').innerText()).trim(), '实际用过，值得推荐')
    const answerBox = await answer.boundingBox()
    const paneBox = await sourcePane.boundingBox()
    assert(answerBox && paneBox && answerBox.x + answerBox.width <= paneBox.x + 1, 'Split-pane source viewer must not overlap the main answer')
    await assertNoHorizontalOverflow('desktop-source-split')
    await capture('03-source-split-desktop.png')
    await sourcePane.getByRole('button', { name: /关闭来源面板/ }).click()
    await sourcePane.waitFor({ state: 'hidden' })

    // 4. Verify real backend persistence and Trace (not mocked fetch)
    const conversationId = new URL(page.url()).searchParams.get('conversation_id')
    assert(conversationId, 'URL must retain the created conversation')
    const response = await context.request.get(baseUrl + '/api/conversations/' + encodeURIComponent(conversationId))
    assert.equal(response.status(), 200, 'Conversation must be persisted in SQLite')
    const conversation = await response.json()
    const saved = conversation.messages.find(m => m.role === 'assistant')
    assert(saved?.trace_id, 'Saved assistant message must include a persisted Trace ID')
    assert(Array.isArray(saved?.sources) && saved.sources.length === 1, 'Saved assistant message must include its bound source')
    const trace = await context.request.get(baseUrl + '/api/traces/' + encodeURIComponent(saved.trace_id))
    assert.equal(trace.status(), 200, 'Trace must be readable through production API')

    // 5. Mobile viewport layout & source drawer check
    await page.setViewportSize({ width: 390, height: 844 })
    await page.waitForTimeout(200)
    await assertNoHorizontalOverflow('mobile-answer')
    await capture('04-answer-mobile.png')

    await answer.getByRole('button', { name: /来源 · 1/ }).click()
    const mobileSourceDialog = page.getByRole('dialog', { name: '回答的消息来源' })
    await mobileSourceDialog.waitFor({ timeout: 10000 })
    await mobileSourceDialog.locator('[data-source-content]').getByText('实际用过，值得推荐').waitFor({ timeout: 12000 })
    await assertNoHorizontalOverflow('mobile-source-drawer')
    await capture('05-source-mobile.png')

    // 5b. Mobile inline model picker popover layout check
    await mobileSourceDialog.getByRole('button', { name: /关闭来源面板/ }).click()
    await page.getByTestId('chat-model-picker').click()
    await page.getByTestId('chat-model-popover').waitFor({ timeout: 5000 })
    await assertNoHorizontalOverflow('mobile-model-popover')
    await capture('04b-model-popover-mobile.png')
    await page.keyboard.press('Escape')

    // 5c. Desktop model picker popover & draft preservation across Admin Console navigation
    await page.setViewportSize({ width: 1280, height: 850 })
    const draft = page.getByRole('textbox', { name: '输入问题' })
    await draft.fill('保留这份草稿')
    await page.getByTestId('chat-model-picker').click()
    await page.getByTestId('chat-model-popover').waitFor({ timeout: 5000 })
    assert.equal(new URL(page.url()).pathname, '/')
    await page.getByTestId('chat-effort-option-high').click()
    assert.equal(await page.getByTestId('chat-model-effort-badge').textContent(), 'high')
    await assertNoHorizontalOverflow('desktop-model-popover')
    await capture('02b-model-popover-desktop.png')
    await page.getByTestId('chat-model-settings').click()
    await page.getByTestId('admin-tab-models').waitFor()
    await page.getByTestId('admin-back-to-chat').click()
    assert.equal(await draft.inputValue(), '保留这份草稿')
    assert.equal(new URL(page.url()).searchParams.get('conversation_id'), conversationId)
  } else if (selectedScopes.has('admin-traces')) {
    // Seed a real persisted trace before any admin-models mutation replaces the scripted runtime.
    await seedTraceViaApi()
  }

  if (selectedScopes.has('admin-overview')) {
    await openAdminTab('overview')
    await assertNoHorizontalOverflow('desktop-admin-overview')
    await capture('06-admin-overview-desktop.png')
  }

  if (selectedScopes.has('admin-models')) {
    await openAdminTab('models')
    await page.getByTestId('admin-web-model-select').waitFor({ timeout: 10000 })
    await assertNoHorizontalOverflow('desktop-admin-models')
    await capture('07-admin-models-desktop.png')

    await page.getByTestId('admin-add-model').click()
    await page.getByLabel('配置名称').fill('office')
    await page.getByLabel('模型 ID').fill('local-chat')
    await page.getByLabel('接口地址').fill('https://example.test/v1')
    await page.getByLabel('API Key').fill('synthetic-credential')
    await page.getByTestId('admin-save-profile').click()
    await page.getByTestId('admin-web-model-select').selectOption('office')
    await page.getByTestId('admin-onebot-model-select').selectOption('deepseek-flash')
    await page.getByTestId('admin-save-models').click()
    await page.getByText(/已写入模型配置文件/).waitFor({ timeout: 5000 })
    await page.reload({ waitUntil: 'networkidle' })
    assert.equal(await page.getByTestId('admin-web-model-select').inputValue(), 'office')
    assert.equal(await page.getByTestId('admin-onebot-model-select').inputValue(), 'deepseek-flash')
    await page.setViewportSize({ width: 390, height: 844 })
    await assertNoHorizontalOverflow('mobile-models')
    await capture('07b-admin-models-mobile.png')
  }

  if (selectedScopes.has('admin-groups')) {
    await openAdminTab('groups')
    await page.getByTestId('admin-group-row-100').waitFor({ timeout: 10000 })
    const waitGroupPatch = async (expectedKeys) => {
      const res = await page.waitForResponse(
        r => r.url().endsWith('/api/admin/groups/100') && r.request().method() === 'PATCH',
        { timeout: 10000 },
      )
      assert.equal(res.status(), 200, 'Group PATCH must succeed')
      const sent = JSON.parse(res.request().postData() || '{}')
      for (const key of expectedKeys) assert(key in sent, `Expected ${key} in group PATCH payload`)
      return res
    }
    const desktopRowBefore = await page.getByTestId('admin-group-row-100').boundingBox()
    const desktopDigestBefore = await page.getByTestId('admin-digest-100').boundingBox()
    const desktopReplyBefore = await page.getByTestId('admin-group-reply-mode-100').boundingBox()
    const ingestPatch = waitGroupPatch(['ingest_enabled'])
    await page.getByTestId('admin-ingest-100').click()
    await ingestPatch
    const replyPatch = waitGroupPatch(['reply_mode'])
    await page.getByTestId('admin-group-reply-mode-100').selectOption('admins_only')
    await replyPatch
    await page.waitForTimeout(200)
    const desktopRowAfter = await page.getByTestId('admin-group-row-100').boundingBox()
    const desktopDigestAfter = await page.getByTestId('admin-digest-100').boundingBox()
    const desktopReplyAfter = await page.getByTestId('admin-group-reply-mode-100').boundingBox()
    assert(
      desktopRowBefore && desktopRowAfter && desktopDigestBefore && desktopDigestAfter && desktopReplyBefore && desktopReplyAfter,
      'Group row controls must have valid bounding boxes',
    )
    assert(
      Math.abs(desktopRowAfter.height - desktopRowBefore.height) <= 1
        && Math.abs(desktopDigestAfter.x - desktopDigestBefore.x) <= 1
        && Math.abs(desktopReplyAfter.x - desktopReplyBefore.x) <= 1,
      `Desktop group row shifted on toggle: rowH ${desktopRowBefore.height}->${desktopRowAfter.height}, digestX ${desktopDigestBefore.x}->${desktopDigestAfter.x}, replyX ${desktopReplyBefore.x}->${desktopReplyAfter.x}`,
    )
    await assertNoHorizontalOverflow('desktop-admin-groups')
    await capture('08-admin-groups-desktop.png')

    // Verify settings button is never clipped at medium desktop widths (940px & 1024px)
    for (const width of [940, 1024]) {
      await page.setViewportSize({ width, height: 850 })
      await page.waitForTimeout(120)
      await assertNoHorizontalOverflow(`desktop-admin-groups-${width}`)
      const tableBox = await page.locator('.admin-group-table').boundingBox()
      const btnBox = await page.getByTestId('admin-group-settings-100').boundingBox()
      assert(
        tableBox && btnBox && btnBox.x >= tableBox.x - 1 && btnBox.x + btnBox.width <= tableBox.x + tableBox.width + 1,
        `Settings button clipped at width=${width}: btn=${JSON.stringify(btnBox)}, table=${JSON.stringify(tableBox)}`,
      )
    }

    await page.setViewportSize({ width: 390, height: 844 })
    await page.waitForTimeout(200)
    const mobileRowBefore = await page.getByTestId('admin-group-row-100').boundingBox()
    const digestPatch = waitGroupPatch(['digest_enabled'])
    await page.getByTestId('admin-digest-100').click()
    await digestPatch
    await page.waitForTimeout(200)
    const mobileRowAfter = await page.getByTestId('admin-group-row-100').boundingBox()
    assert(
      mobileRowBefore && mobileRowAfter && Math.abs(mobileRowAfter.height - mobileRowBefore.height) <= 1,
      `Mobile group row height shifted on toggle: ${mobileRowBefore?.height}->${mobileRowAfter?.height}`,
    )
    await page.getByTestId('admin-group-reply-mode-100').selectOption('allowlist')
    await page.getByTestId('admin-group-allowlist-100').fill('123456')
    const allowlistPatch = waitGroupPatch(['reply_mode', 'reply_allowlist_user_ids'])
    await page.getByTestId('admin-group-save-100').click()
    await allowlistPatch
    await page.getByText(/详情设置已热更新/).waitFor({ timeout: 10000 })
    await page.waitForTimeout(200)
    await assertNoHorizontalOverflow('mobile-groups')
    await capture('08b-admin-groups-mobile.png')
  }

  if (selectedScopes.has('admin-traces')) {
    await openAdminTab('traces')
    await page.getByTestId('admin-trace-detail').getByText('这个项目有没有实际使用反馈？').waitFor({ timeout: 10000 })
    await assertNoHorizontalOverflow('desktop-admin-traces')
    await capture('09-admin-traces-desktop.png')

    await page.setViewportSize({ width: 390, height: 844 })
    await page.waitForTimeout(200)
    await assertNoHorizontalOverflow('mobile-admin-traces')
    await capture('10-admin-mobile.png')
  }

  assert(!events.some(e => e.type === 'pageerror'), 'Browser raised an unhandled JavaScript error')
  for (const shot of screenshots) console.log('SCREENSHOT:', shot)
  console.log(`BROWSER_E2E_PASS: scopes=${selectedList.join(',')} (${screenshots.length} screenshots)`)
} catch (error) {
  if (page) await page.screenshot({ path: join(evidenceDir, 'browser-failure.png'), fullPage: true }).catch(() => {})
  console.error('BROWSER_E2E_FAIL:', error?.stack ?? error)
  process.exitCode = 1
} finally {
  writeFileSync(join(evidenceDir, 'network-and-errors.json'), JSON.stringify(events, null, 2) + '\n')
  if (browser) await browser.close().catch(() => {})
}
