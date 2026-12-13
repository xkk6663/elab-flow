import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { noProxyMatches, parseProxyEnv, proxyForUrl } from '../src/adapters/env/proxy.ts'

test('parseProxyEnv：大小写两套都认，HTTPS/HTTP/ALL 各归各位', () => {
  const a = parseProxyEnv({ HTTPS_PROXY: 'http://127.0.0.1:7890', HTTP_PROXY: 'http://127.0.0.1:7891' })
  assert.equal(a.httpsProxy, 'http://127.0.0.1:7890')
  assert.equal(a.httpProxy, 'http://127.0.0.1:7891')
  const b = parseProxyEnv({ https_proxy: 'http://127.0.0.1:7892', all_proxy: 'socks5://127.0.0.1:1080' })
  assert.equal(b.httpsProxy, 'http://127.0.0.1:7892')
  assert.equal(b.allProxy, 'socks5://127.0.0.1:1080')
  assert.equal(parseProxyEnv({}).httpsProxy, undefined)
})

test('NO_PROXY：通配、域名后缀、前导点、host:port 都命中', () => {
  assert.equal(noProxyMatches('github.com', 443, '*'), true)
  assert.equal(noProxyMatches('github.com', 443, 'github.com'), true)
  assert.equal(noProxyMatches('api.github.com', 443, '.github.com'), true)
  assert.equal(noProxyMatches('api.github.com', 443, '*.github.com'), true)
  assert.equal(noProxyMatches('api.github.com', 443, 'github.com'), true)
  assert.equal(noProxyMatches('notgithub.com', 443, 'github.com'), false)
  assert.equal(noProxyMatches('github.com', 443, 'github.com:8080'), false)
  assert.equal(noProxyMatches('github.com', 8080, 'github.com:8080'), true)
  assert.equal(noProxyMatches('github.com', 443, ''), false)
  assert.equal(noProxyMatches('github.com', 443, ' example.com , github.com '), true)
  // Windows「绕过代理」列表的 <local>：不带点的主机名直连
  assert.equal(noProxyMatches('intranet', 443, '<local>'), true)
  assert.equal(noProxyMatches('github.com', 443, '<local>'), false)
})

test('proxyForUrl：https 目标优先 https_proxy，NO_PROXY 命中则直连', () => {
  const settings = { httpsProxy: 'http://p1:1', httpProxy: 'http://p2:2', noProxy: 'internal.example' }
  assert.equal(proxyForUrl('https://github.com/a.zip', settings)?.hostname, 'p1')
  assert.equal(proxyForUrl('https://internal.example/a.zip', settings), null)
})

test('proxyForUrl：只有 ALL_PROXY 时兜底；缺 scheme 补 http://', () => {
  assert.equal(proxyForUrl('https://github.com/x', { allProxy: '127.0.0.1:7890' })?.href, 'http://127.0.0.1:7890/')
  assert.equal(proxyForUrl('https://github.com/x', {})?.href, undefined)
})

test('proxyForUrl：无环境变量时用系统代理兜底，系统代理也没则直连', () => {
  assert.equal(proxyForUrl('https://github.com/x', {}, '127.0.0.1:7890')?.href, 'http://127.0.0.1:7890/')
  assert.equal(proxyForUrl('https://github.com/x', {}, null), null)
})

test('proxyForUrl：坏代理串不抛异常，退回直连/兜底', () => {
  assert.equal(proxyForUrl('https://github.com/x', { httpsProxy: 'http://[bad' }, null), null)
})

test('内核仓库可被 ELAB_KERNEL_REPO 覆盖，但只接受 https', async () => {
  const mod = await import('../src/adapters/env/kernel-download.ts')
  const original = process.env.ELAB_KERNEL_REPO
  try {
    process.env.ELAB_KERNEL_REPO = 'https://mirror.example/elab-flow/'
    assert.equal(mod.kernelRepo(), 'https://mirror.example/elab-flow')
    process.env.ELAB_KERNEL_REPO = 'http://plain.example/x'
    assert.equal(mod.kernelRepo(), mod.ELAB_REPO)
    delete process.env.ELAB_KERNEL_REPO
    assert.equal(mod.kernelRepo(), mod.ELAB_REPO)
  } finally {
    if (original === undefined) delete process.env.ELAB_KERNEL_REPO
    else process.env.ELAB_KERNEL_REPO = original
  }
})

test('环境包清单里每个工具都钉了 64 位 sha256（不允许 TOFU 回流）', () => {
  const url = new URL('../envpacks/manifest.json', import.meta.url)
  const manifest = JSON.parse(readFileSync(url, 'utf8'))
  const offenders = []
  for (const pack of manifest.packs) {
    for (const tool of pack.tools) {
      if (!/^[0-9a-f]{64}$/.test(String(tool.sha256 ?? ''))) offenders.push(`${pack.id}/${tool.id}`)
      if (!/^https:\/\//.test(String(tool.url ?? ''))) offenders.push(`${pack.id}/${tool.id} (url)`)
    }
  }
  assert.deepEqual(offenders, [], `以下工具缺 sha256 或 URL 非 https：${offenders.join(', ')}`)
})
