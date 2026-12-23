import assert from 'node:assert/strict'
import http from 'node:http'
import { chmodSync, mkdtempSync, readFileSync, rmSync, statSync } from 'node:fs'
import { test } from 'node:test'
import { gateway } from './cloud.mjs'

function makeRequest(port, host, path, headers = {}, method = 'GET') {
  return new Promise((resolve, reject) => {
    http.request(
      { hostname: '127.0.0.1', port, path, headers: { host, ...headers }, method },
      res => {
        let data = ''
        res.on('data', chunk => { data += chunk })
        res.on('end', () => resolve({ code: res.statusCode, headers: res.headers, data }))
      },
    ).on('error', reject).end()
  })
}

test('origin-bound persistent session, server-side expiry, multi-browser logout, and persistence failure handling', async t => {
  const dir = mkdtempSync('/tmp/trivae-test-')
  const socketPath = dir + '/web.sock'
  const sessionFile = dir + '/sessions.json'
  const upstream = http.createServer((req, res) => {
    res.setHeader('Set-Cookie', 'private=response')
    res.end(`${req.url}|${req.headers.cookie || 'public'}`)
  })
  let logins = 0
  let clock = 1_700_000_000_000
  const startGateway = () => gateway(
    async () => ({ socketPath, cookie: async () => 'login=' + ++logins }),
    { sessionFile, now: () => clock },
  )
  let gw = startGateway()
  t.after(() => {
    try { chmodSync(dir, 0o700) } catch { /* ignore cleanup error */ }
    upstream.close()
    gw.server.close()
    rmSync(dir, { recursive: true, force: true })
  })
  await new Promise(resolve => upstream.listen(socketPath, resolve))
  await new Promise(resolve => gw.server.listen(0, '127.0.0.1', resolve))

  const req = (path, headers = {}, method = 'GET') =>
    makeRequest(gw.server.address().port, 'trivae.localhost:18710', path, headers, method)

  // Unauthenticated API access is rejected; SPA routes serve origin-bound shell.
  const unauthApi = await req('/api/readiness')
  assert.equal(unauthApi.code, 403)
  assert.ok(JSON.parse(unauthApi.data).detail)
  for (const route of ['/', '/admin', '/admin?tab=models', '/digests', '/digests/2026-12-23']) {
    const page = await req(route, { 'sec-fetch-site': 'none' })
    assert.equal(page.code, 200)
    assert.match(page.data, /localStorage\.getItem\('trivae'\)/)
  }

  // Mint ticket for browser 1; response sets NO cookies (preserves port-level origin isolation).
  const url1 = new URL(gw.issue())
  const origin = url1.origin
  const grant1 = await req('/_session', { origin, 'sec-fetch-site': 'same-origin', 'x-ticket': url1.hash.slice(1) }, 'POST')
  assert.equal(grant1.code, 200)
  assert.equal(grant1.headers['set-cookie'], undefined)
  assert.match(grant1.data, /^[a-f0-9]{64}$/)
  const session1 = { 'x-trivae-session': grant1.data }
  assert.equal(statSync(sessionFile).mode & 0o777, 0o600)

  // Cookie auth is rejected, ticket is single-use, and expired tickets are rejected.
  assert.equal((await req('/api/readiness', { cookie: 'trivae_mac=' + grant1.data })).code, 403)
  assert.equal((await req('/_session', { origin, 'x-ticket': url1.hash.slice(1) }, 'POST')).code, 403)
  const expiringUrl = new URL(gw.issue())
  clock += 61_000
  assert.equal((await req('/_session', { origin, 'x-ticket': expiringUrl.hash.slice(1) }, 'POST')).code, 403)

  // Origin, Host, Sec-Fetch-Site (including same-site localhost:*), and blocked paths are rejected.
  assert.equal((await req('/api/readiness', { ...session1, host: 'external.example' })).code, 403)
  assert.equal((await req('/api/readiness', { ...session1, origin: 'https://external.example' }, 'POST')).code, 403)
  assert.equal((await req('/api/readiness', { ...session1, 'sec-fetch-site': 'same-site' })).code, 403)
  assert.equal((await req('/api/readiness', { ...session1, 'sec-fetch-site': 'cross-site' })).code, 403)
  assert.equal((await req('/api/traces/t/%72eveal', { ...session1, origin }, 'POST')).code, 403)
  assert.equal((await req('/api/admin/auth/login', { ...session1, origin }, 'POST')).code, 403)
  assert.equal((await req('/%E0%A4%A', session1)).code, 403)

  // Public & admin APIs work and never leak upstream cookies.
  assert.equal((await req('/api/readiness', session1)).data, '/api/readiness|public')
  for (const id of [1, 2]) {
    const result = await req('/api/admin/auth/status', { ...session1, 'sec-fetch-site': 'same-origin' })
    assert.equal(result.code, 200)
    assert.equal(result.data, '/api/admin/auth/status|login=' + id)
    assert.equal(result.headers['set-cookie'], undefined)
  }

  // Browser 2 activates independently; restarting the gateway preserves both persisted sessions.
  const url2 = new URL(gw.issue())
  const grant2 = await req('/_session', { origin, 'x-ticket': url2.hash.slice(1) }, 'POST')
  assert.equal(grant2.code, 200)
  const session2 = { 'x-trivae-session': grant2.data }

  await new Promise(resolve => gw.server.close(resolve))
  gw = startGateway()
  await new Promise(resolve => gw.server.listen(0, '127.0.0.1', resolve))

  assert.equal((await req('/api/readiness', session1)).code, 200)
  assert.equal((await req('/api/readiness', session2)).code, 200)

  // Persistence failure during logout returns 503 JSON and keeps browser 1's session intact.
  chmodSync(dir, 0o500)
  const failedLogout = await req('/api/admin/auth/logout', { ...session1, origin }, 'POST')
  assert.equal(failedLogout.code, 503)
  assert.ok(JSON.parse(failedLogout.data).detail)
  assert.equal((await req('/api/readiness', session1)).code, 200)
  chmodSync(dir, 0o700)

  // Successful logout revokes only browser 1; browser 2 stays active.
  const logout1 = await req('/api/admin/auth/logout', { ...session1, origin }, 'POST')
  assert.equal(logout1.code, 200)
  assert.equal((await req('/api/readiness', session1)).code, 403)
  assert.equal((await req('/api/readiness', session2)).code, 200)

  const persisted = JSON.parse(readFileSync(sessionFile, 'utf8')).sessions
  assert.equal(persisted.length, 1)
  assert.equal(typeof persisted[0].expiresAt, 'number')

  // Server-side expiry invalidates browser 2 both live and after gateway restart.
  clock += 366 * 24 * 60 * 60 * 1000
  assert.equal((await req('/api/readiness', session2)).code, 403)
  await new Promise(resolve => gw.server.close(resolve))
  gw = startGateway()
  await new Promise(resolve => gw.server.listen(0, '127.0.0.1', resolve))
  assert.equal((await req('/api/readiness', session2)).code, 403)
})
