// Private Mac launcher. Only the local user's Unix socket can issue browser tickets.
import { spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, rmSync } from 'node:fs'
import http from 'node:http'
import { homedir } from 'node:os'
import { createInterface } from 'node:readline'

const dir = homedir() + '/.config/trivae/cloud'
const socketPath = dir + '/web.sock'
const bridgeSocketPath = dir + '/chatgpt-bridge.sock'
const origin = 'http://trivae.localhost:18710'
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
<script>
const ticket = location.hash.slice(1)
history.replaceState(null, '', '/')
fetch('/_session', {method:'POST',headers:{'X-Ticket':ticket}}).then(r=>{
  if (r.ok) r.text().then(key => {
    sessionStorage.setItem('trivae', key)
    location.replace('/')
  })
  else document.body.textContent='入口已过期，请重新打开 Trivae 云端。'
})
</script><body>正在连接 Trivae…</body>`

// Browser storage and the session header are origin-bound, including the port.
const shell = `<!doctype html><meta charset=utf-8><title>Trivae</title>
<body>正在连接 Trivae…<script>
const transport = window.fetch.bind(window)
window.fetch = async (input, options) => {
  const request = new Request(input, options)
  const url = new URL(request.url)
  if (url.origin !== location.origin) return transport(request)
  request.headers.set('X-Trivae-Session', sessionStorage.getItem('trivae') || '')
  const response = await transport(request, {redirect:'error'})
  if (url.pathname === '/api/admin/auth/logout' && response.ok) {
    sessionStorage.removeItem('trivae')
    location.replace('/')
  }
  return response
}
fetch('/index.html').then(async response => {
  if (!response.ok) {
    document.body.textContent = await response.text()
    return
  }
  const html = await response.text()
  document.open()
  document.write(html)
  document.close()
})
</script>`

export function gateway(upstream) {
  let ticket, expires, session
  function issue() {
    ticket = random()
    expires = Date.now() + 60000
    return origin + '/_open#' + ticket
  }
  const server = http.createServer(async (req, res) => {
    const { headers, method, url } = req
    const reject = (code = 403) => res.writeHead(code, {'Content-Type':'text/plain;charset=utf-8'})
      .end(code === 403 ? '请从本机的 Trivae 云端应用重新打开。' : '云端暂时不可用，请稍后刷新。')
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader('X-Frame-Options', 'DENY')
    res.setHeader('Referrer-Policy', 'no-referrer')
    if ('http://' + headers.host !== origin || (headers.origin && headers.origin !== origin)
      || (method !== 'GET' && method !== 'HEAD' && headers.origin !== origin)) return reject()
    if (method === 'GET' && url === '/_open') return res.writeHead(200, {'Content-Type':'text/html'}).end(bootstrap)
    if (method === 'POST' && url === '/_session') {
      if (!ticket || headers['x-ticket'] !== ticket || Date.now() > expires) return reject()
      ticket = undefined
      session = random()
      return res.writeHead(200, {'Content-Type':'text/plain'}).end(session)
    }
    if (method === 'GET' && /^\/(?:admin\/?)?(?:\?|$)/.test(url)) {
      return res.writeHead(200, {'Content-Type':'text/html'}).end(shell)
    }
    const asset = method === 'GET' && /^\/(?:favicon\.svg|assets\/[a-zA-Z0-9_-]+\.(?:js|css))$/.test(url)
    if (!session || (!asset && headers['x-trivae-session'] !== session)) return reject()
    if (method === 'POST' && url === '/api/admin/auth/logout') {
      session = undefined
      return res.writeHead(200, {'Content-Type':'application/json'}).end('{"status":"ok"}')
    }
    try {
      const path = decodeURIComponent(url.split('?')[0])
      if (!path.startsWith('/') || path.startsWith('//') || /^\/api\/traces\/.*\/(path|reveal)\/?$/.test(path)) return reject()
      if (path === '/api/admin/auth/login') return reject()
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
  const { server, issue } = gateway(ensureTunnel)
  server.listen(18710, '127.0.0.1', () => {
    const control = dir + '/open.sock'
    rmSync(control, { force: true })
    http.createServer((_, res) => res.end(issue())).listen(control)
  })
}
