// Private Mac launcher. Only the local user's Unix socket can issue browser activation tickets.
import { spawn } from 'node:child_process'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import http from 'node:http'
import { homedir } from 'node:os'
import { dirname } from 'node:path'
import { createInterface } from 'node:readline'

const dir = homedir() + '/.config/trivae/cloud'
const socketPath = dir + '/web.sock'
const bridgeSocketPath = dir + '/chatgpt-bridge.sock'
const defaultSessionFile = dir + '/sessions.json'
const defaultOrigin = 'http://trivae.localhost:18710'
const sessionTtlMs = 365 * 24 * 60 * 60 * 1000
const ticketTtlMs = 60_000
const maxSessions = 16
const maxTickets = 16
const tokenPattern = /^[a-f0-9]{64}$/
const random = () => randomBytes(32).toString('hex')

// Exchange the server-side password for a short-lived upstream cookie over SSH.
// It stays in the proxy. No forwarded TCP listener or password on the Mac.
const remote = `cd /opt/trivae && .venv/bin/python -u -c '
import json, sys, http.client
from pathlib import Path
from trivae.config.dotenv import load_environment_file
print("ready")
for line in sys.stdin:
    env = {}
    load_environment_file(Path(".env.admin"), environ=env)
    conn = http.client.HTTPConnection("127.0.0.1",8000,timeout=8)
    conn.request("POST","/api/admin/auth/login",json.dumps({"password":env["TRIVAE_ADMIN_PASSWORD"]}),
                 {"Content-Type":"application/json"})
    response = conn.getresponse()
    print(response.getheader("Set-Cookie","").split(";")[0] if response.status == 200 else "failed")
    conn.close()
'`

function connect(target) {
  const child = spawn('/usr/bin/ssh', [
    '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=8',
    '-oServerAliveInterval=15', '-oServerAliveCountMax=2', '-oExitOnForwardFailure=yes',
    '-oStreamLocalBindUnlink=yes', '-L', socketPath + ':127.0.0.1:8000', target, remote,
  ])
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]()
  child.stdin.on('error', () => child.kill())
  async function read() {
    const timeout = setTimeout(() => child.kill(), 15000)
    try { return (await lines.next()).value } finally { clearTimeout(timeout) }
  }
  const ready = read().then(value => {
    if (value !== 'ready') throw Error('SSH unavailable')
  })
  let login
  return {
    child, ready,
    cookie() {
      if (!login) {
        child.stdin.write('login\n')
        login = read().then(value => {
          if (!/^trivae_admin_session=[a-z0-9.]+$/.test(value)) throw Error('Login failed')
          return value
        }).finally(() => { login = undefined })
      }
      return login
    },
  }
}

const bootstrap = `<!doctype html><meta charset=utf-8><title>Trivae</title>
<body>正在激活 Trivae 浏览器会话…</body>
<script>
const ticket = location.hash.slice(1)
history.replaceState(null, '', '/')
if (!ticket) {
  document.body.textContent = '激活链接无效，请重新从本机打开 Trivae 云端。'
} else {
  const headers = { 'X-Ticket': ticket }
  const previous = localStorage.getItem('trivae')
  if (previous) headers['X-Trivae-Session'] = previous
  fetch('/_session', { method: 'POST', headers }).then(async r => {
    if (r.ok) {
      localStorage.setItem('trivae', await r.text())
      location.replace('/')
    } else {
      document.body.textContent = '激活链接已过期，请重新从本机打开 Trivae 云端。'
    }
  }).catch(() => {
    document.body.textContent = '无法连接本机代理，请稍后重试。'
  })
}
</script>`

function renderShell(origin) {
  const unauthenticatedBody = `<main style="font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:460px;margin:14vh auto;padding:0 20px;color:#1f2328;line-height:1.6">
<h1 style="font-size:18px;margin:0 0 8px">当前浏览器尚未授权访问 Trivae</h1>
<p style="margin:0;color:#57606a;font-size:14px">双击一次本机「Trivae 云端」应用完成授权后，即可直接收藏或打开 <code style="background:#f6f8fa;padding:2px 6px;border-radius:4px;font-size:12px">${origin}</code>，无需再次通过应用启动。</p>
</main>`

  // Browser storage and the X-Trivae-Session header are strictly origin-bound (including port).
  return `<!doctype html><meta charset=utf-8><title>Trivae</title>
<body>正在连接 Trivae…</body>
<script>
const unauthHtml = ${JSON.stringify(unauthenticatedBody)}
const initialKey = localStorage.getItem('trivae')
if (!initialKey) {
  document.body.innerHTML = unauthHtml
} else {
  const transport = window.fetch.bind(window)
  const onLogoutSync = e => {
    if (e.key === 'trivae' && !e.newValue) location.replace('/')
  }
  window.fetch = async (input, options) => {
    const request = new Request(input, options)
    const url = new URL(request.url)
    if (url.origin !== location.origin) return transport(request)
    request.headers.set('X-Trivae-Session', localStorage.getItem('trivae') || '')
    const response = await transport(request, { redirect: 'error' })
    if (request.method === 'POST' && url.pathname === '/api/admin/auth/logout' && response.ok) {
      localStorage.removeItem('trivae')
      location.replace('/')
    }
    return response
  }
  fetch('/index.html').then(async response => {
    if (response.status === 403) {
      localStorage.removeItem('trivae')
      document.body.innerHTML = unauthHtml
      return
    }
    if (!response.ok) {
      document.body.textContent = await response.text()
      return
    }
    const html = await response.text()
    document.open()
    document.write(html)
    document.close()
    // document.open() 会清空已有事件监听，必须在 document.close() 后绑定跨标签登出同步。
    window.addEventListener('storage', onLogoutSync)
  }).catch(() => {
    document.body.textContent = '云端暂时不可用，请稍后刷新。'
  })
}
</script>`
}

function matchToken(candidate, tokens) {
  if (typeof candidate !== 'string' || !tokenPattern.test(candidate)) return null
  const candidateBuf = Buffer.from(candidate, 'hex')
  let matched = null
  for (const token of tokens) {
    if (!tokenPattern.test(token)) continue
    if (timingSafeEqual(candidateBuf, Buffer.from(token, 'hex'))) matched = token
  }
  return matched
}

function loadSessions(sessionFile, currentNow) {
  if (!sessionFile || !existsSync(sessionFile)) return []
  try {
    const parsed = JSON.parse(readFileSync(sessionFile, 'utf8'))
    const raw = Array.isArray(parsed?.sessions) ? parsed.sessions : []
    const seen = new Set()
    const valid = []
    for (const item of raw) {
      if (
        !item
        || typeof item !== 'object'
        || typeof item.token !== 'string'
        || !tokenPattern.test(item.token)
        || typeof item.expiresAt !== 'number'
        || !Number.isFinite(item.expiresAt)
        || item.expiresAt <= currentNow
        || seen.has(item.token)
      ) continue
      seen.add(item.token)
      valid.push({ token: item.token, expiresAt: item.expiresAt })
    }
    return valid.slice(-maxSessions)
  } catch (err) {
    process.stderr.write(`warning: failed to read ${sessionFile}: ${err.message}\n`)
    return []
  }
}

function saveSessions(sessionFile, sessions) {
  if (!sessionFile) return
  mkdirSync(dirname(sessionFile), { recursive: true, mode: 0o700 })
  const tmp = `${sessionFile}.tmp.${process.pid}.${randomBytes(4).toString('hex')}`
  try {
    writeFileSync(tmp, JSON.stringify({ sessions }, null, 2) + '\n', { mode: 0o600 })
    renameSync(tmp, sessionFile)
  } catch (err) {
    rmSync(tmp, { force: true })
    throw err
  }
}

export function gateway(upstream, options = {}) {
  const origin = options.origin ?? defaultOrigin
  const shell = renderShell(origin)
  const sessionFile = options.sessionFile ?? null
  const now = options.now ?? (() => Date.now())
  const tickets = new Map()
  let sessions = loadSessions(sessionFile, now())

  function pruneTickets() {
    const current = now()
    for (const [token, expiresAt] of tickets) {
      if (current > expiresAt) tickets.delete(token)
    }
  }

  function activeSessions() {
    const current = now()
    return sessions.filter(item => item.expiresAt > current)
  }

  function issue() {
    pruneTickets()
    const token = random()
    tickets.set(token, now() + ticketTtlMs)
    while (tickets.size > maxTickets) {
      tickets.delete(tickets.keys().next().value)
    }
    return origin + '/_open#' + token
  }

  const server = http.createServer(async (req, res) => {
    const { headers, method, url = '/' } = req
    const reject = (code = 403, detail) => {
      if (url.startsWith('/api/')) {
        const message = detail || (code === 403
          ? '当前浏览器尚未授权，请先打开本机「Trivae 云端」完成一次绑定。'
          : '云端暂时不可用，请稍后刷新。')
        return res.writeHead(code, { 'Content-Type': 'application/json;charset=utf-8' })
          .end(JSON.stringify({ detail: message }))
      }
      return res.writeHead(code, { 'Content-Type': 'text/plain;charset=utf-8' })
        .end(detail || (code === 403 ? '请从本机的 Trivae 云端应用完成一次激活。' : '云端暂时不可用，请稍后刷新。'))
    }
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader('X-Frame-Options', 'DENY')
    res.setHeader('Referrer-Policy', 'no-referrer')

    // Host + Origin + Sec-Fetch-Site 联合拦截跨站与本机其他端口（same-site）访问。
    const fetchSite = headers['sec-fetch-site']
    if (
      'http://' + headers.host !== origin
      || (headers.origin && headers.origin !== origin)
      || (method !== 'GET' && method !== 'HEAD' && headers.origin !== origin)
      || (fetchSite && fetchSite !== 'same-origin' && fetchSite !== 'none')
    ) return reject()

    if (method === 'GET' && url === '/_open') {
      return res.writeHead(200, { 'Content-Type': 'text/html;charset=utf-8' }).end(bootstrap)
    }
    if (method === 'POST' && url === '/_session') {
      pruneTickets()
      const matchedTicket = matchToken(headers['x-ticket'], tickets.keys())
      if (!matchedTicket) return reject()
      tickets.delete(matchedTicket)
      const currentList = activeSessions()
      const previousToken = matchToken(headers['x-trivae-session'], currentList.map(item => item.token))
      const nextToken = random()
      const nextList = currentList.filter(item => item.token !== previousToken)
      nextList.push({ token: nextToken, expiresAt: now() + sessionTtlMs })
      const trimmed = nextList.slice(-maxSessions)
      try {
        saveSessions(sessionFile, trimmed)
      } catch {
        return reject(503, '保存本机授权会话失败，请稍后重试。')
      }
      sessions = trimmed
      return res.writeHead(200, { 'Content-Type': 'text/plain;charset=utf-8' }).end(nextToken)
    }
    if (method === 'GET' && /^\/(?:(?:admin|digests)(?:\/[^?]*)?)?(?:\?|$)/.test(url)) {
      return res.writeHead(200, { 'Content-Type': 'text/html;charset=utf-8' }).end(shell)
    }

    const currentList = activeSessions()
    if (currentList.length !== sessions.length) sessions = currentList
    const asset = method === 'GET' && /^\/(?:favicon\.svg|assets\/[a-zA-Z0-9_-]+\.(?:js|css))$/.test(url)
    const activeToken = matchToken(headers['x-trivae-session'], currentList.map(item => item.token))
    if (currentList.length === 0 || (!asset && !activeToken)) return reject()

    let path
    try {
      path = decodeURIComponent(url.split('?')[0])
    } catch {
      return reject()
    }
    if (!path.startsWith('/') || path.startsWith('//') || /^\/api\/traces\/.*\/(path|reveal)\/?$/.test(path)) return reject()
    if (path === '/api/admin/auth/login') return reject()
    if (method === 'POST' && path === '/api/admin/auth/logout') {
      if (!activeToken) return reject()
      const remaining = currentList.filter(item => item.token !== activeToken)
      try {
        saveSessions(sessionFile, remaining)
      } catch {
        return reject(503, '注销本机授权会话失败，请稍后重试。')
      }
      sessions = remaining
      return res.writeHead(200, { 'Content-Type': 'application/json;charset=utf-8' }).end('{"status":"ok"}')
    }

    try {
      const remote = await upstream()
      const forward = { host: '127.0.0.1:8000', 'x-forwarded-host': headers.host }
      for (const key of ['content-type', 'accept', 'x-trivae-filename']) {
        if (headers[key]) forward[key] = headers[key]
      }
      if (path.startsWith('/api/admin/')) forward.cookie = await remote.cookie()
      const proxy = http.request({ socketPath: remote.socketPath, method, path: url, headers: forward, agent: false }, reply => {
        for (const key of ['content-type', 'content-disposition', 'content-encoding']) {
          if (reply.headers[key]) res.setHeader(key, reply.headers[key])
        }
        reply.on('error', () => res.destroy())
        reply.pipe(res.writeHead(reply.statusCode))
      })
      res.on('close', () => proxy.destroy())
      proxy.on('error', () => res.headersSent ? res.destroy() : reject(502))
      req.pipe(proxy)
    } catch {
      reject(503)
    }
  })
  return { server, issue }
}

function startBridge(target) {
  const py = process.env.TRIVAE_CHATGPT_BRIDGE_PYTHON
  const script = process.env.TRIVAE_CHATGPT_BRIDGE_SCRIPT || (dir + '/scripts/macos/chatgpt_bridge.py')
  const portRaw = process.env.TRIVAE_CHATGPT_BRIDGE_PORT || '18715'
  if (!py || !existsSync(py) || !existsSync(script) || !target) return null
  const port = Number(portRaw)
  if (!Number.isInteger(port) || port <= 0 || port > 65535) return null
  let bridgeChild = null
  let reverseSsh = null
  let bridgeTimer = null
  let sshTimer = null
  let stopped = false

  const launchBridge = () => {
    if (stopped) return
    rmSync(bridgeSocketPath, { force: true })
    bridgeChild = spawn(py, [script, '--socket', bridgeSocketPath], { stdio: ['ignore', 'ignore', 'inherit'] })
    bridgeChild.once('close', () => {
      bridgeChild = null
      if (!stopped) bridgeTimer = setTimeout(launchBridge, 3000)
    })
  }

  // 独立于网页 -L 隧道维持 -R 反向映射：反向端口冲突或波动绝不拖垮 Mac 网页入口。
  const launchReverseSsh = () => {
    if (stopped) return
    reverseSsh = spawn('/usr/bin/ssh', [
      '-N', '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=8',
      '-oServerAliveInterval=15', '-oServerAliveCountMax=2', '-oExitOnForwardFailure=yes',
      '-R', `127.0.0.1:${port}:${bridgeSocketPath}`, target,
    ], { stdio: ['ignore', 'ignore', 'inherit'] })
    reverseSsh.once('close', () => {
      reverseSsh = null
      if (!stopped) sshTimer = setTimeout(launchReverseSsh, 5000)
    })
  }

  launchBridge()
  sshTimer = setTimeout(launchReverseSsh, 1000)
  return {
    stop() {
      stopped = true
      if (bridgeTimer) clearTimeout(bridgeTimer)
      if (sshTimer) clearTimeout(sshTimer)
      if (reverseSsh) reverseSsh.kill()
      if (bridgeChild) bridgeChild.kill()
      rmSync(bridgeSocketPath, { force: true })
    },
  }
}

if (import.meta.main) {
  process.umask(0o077)
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const target = process.argv[2]
  const bridge = startBridge(target)
  let tunnel
  const ensureTunnel = async () => {
    if (!tunnel) {
      tunnel = connect(target)
      tunnel.child.once('close', () => { tunnel = undefined })
    }
    await tunnel.ready
    return { socketPath, cookie: tunnel.cookie }
  }
  const shutdown = () => {
    if (tunnel) tunnel.child.kill()
    if (bridge) bridge.stop()
    process.exit(0)
  }
  process.on('SIGTERM', shutdown)
  process.on('SIGINT', shutdown)
  const { server, issue } = gateway(ensureTunnel, { sessionFile: defaultSessionFile })
  server.listen(18710, '127.0.0.1', () => {
    const control = dir + '/open.sock'
    rmSync(control, { force: true })
    http.createServer((_, res) => res.end(issue())).listen(control)
  })
}
