import assert from 'node:assert/strict'
import http from 'node:http'
import { mkdtempSync, rmSync } from 'node:fs'
import { test } from 'node:test'
import { gateway } from './cloud.mjs'

test('private browser grant, origin isolation, admin refresh and logout', async t => {
  const dir = mkdtempSync('/tmp/trivae-test-')
  const socketPath = dir + '/web.sock'
  const upstream = http.createServer((req, res) => {
    res.setHeader('Set-Cookie', 'private=response')
    res.end(req.headers.cookie || 'public')
  })
  let logins = 0
  const { server, issue } = gateway(async () => ({ socketPath, cookie: async () => 'login=' + ++logins }))
  t.after(() => { upstream.close(); server.close(); rmSync(dir, { recursive:true, force:true }) })
  await new Promise(resolve => upstream.listen(socketPath, resolve))
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const url = new URL(issue())
  const origin = url.origin
  const request = (path, headers = {}, method = 'GET') => new Promise((resolve, reject) => {
    http.request({ hostname:'127.0.0.1', port:server.address().port, path, headers:{ host:url.host, ...headers }, method }, res => {
      let data = ''
      res.on('data', chunk => { data += chunk })
      res.on('end', () => resolve({ code:res.statusCode, headers:res.headers, data }))
    }).on('error', reject).end()
  })
  const grant = () => request('/_session', {origin, 'x-ticket':url.hash.slice(1)}, 'POST')
  assert.equal((await request('/api/readiness')).code, 403)
  const session = {'x-trivae-session': (await grant()).data}
  assert.equal((await request('/api/readiness', {cookie: 'trivae_mac=' + session['x-trivae-session']})).code, 403)
  assert.equal((await grant()).code, 403)
  assert.equal((await request('/api/readiness', {...session,host:'external.example'})).code, 403)
  assert.equal((await request('/api/readiness', {...session,origin:'https://external.example'},'POST')).code, 403)
  assert.equal((await request('/api/traces/t/%72eveal', {...session,origin},'POST')).code, 403)
  assert.equal((await request('/api/readiness', {...session})).data, 'public')
  for (const id of [1, 2]) {
    const result = await request('/api/admin/auth/status', {...session})
    assert.equal(result.data, 'login=' + id)
    assert.equal(result.headers['set-cookie'], undefined)
  }
  assert.equal((await request('/api/admin/auth/logout', {...session,origin}, 'POST')).code, 200)
  assert.equal((await request('/api/readiness', {...session})).code, 403)
})
