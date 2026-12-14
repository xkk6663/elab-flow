/**
 * `GET/POST /elab/tools` 路由门禁（设置页「工具能力」的数据面）。
 *
 * 守五件事：
 *  1. GET 返回 catalog / state / mcp / mode 四段；**MCP 段失败不影响其余**（设置页不整页报错）。
 *  2. POST 只认 `{ name: string, enabled: boolean }`；坏 JSON / 缺字段 / 未知工具 / 注册失败各有明确状态码。
 *  3. 非 GET/POST → 405 + Allow。
 *  4. 连接围栏：旧宿主的 `requestRejection` 拒绝时 403（0.3 无该方法时放行，交给传输层）。
 *  5. 路由挂在 ctx.effect 上，卸载时真的摘掉。
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { Readable } from 'node:stream'

import { applyToolsRoute } from '../src/adapters/kernel-http/tools-route.ts'
import { toolCatalog } from '../src/domain/tools.ts'

/** 假宿主：捕获注册的路由 + effect 回调。 */
function makeCtx({ connection } = {}) {
  const routes = []
  const effects = []
  return {
    routes,
    effects,
    connection,
    effect(fn, label) {
      effects.push({ fn, label })
      const dispose = fn()
      return typeof dispose === 'function' ? dispose : () => {}
    },
  }
}

function capture(ctx) {
  // ★ 注入的 register 与 registerOnce 同签名：register(ctx, route) → disposer
  return (_host, route) => {
    ctx.routes.push(route)
    return () => {
      ctx.routes.splice(ctx.routes.indexOf(route), 1)
    }
  }
}

/** 假 req/res：req 是真 Readable（走真实的 body 读取路径）。 */
async function call(route, { method = 'GET', url = '/elab/tools', body } = {}) {
  const payload = body === undefined ? [] : [typeof body === 'string' ? body : JSON.stringify(body)]
  const req = Readable.from(payload)
  req.method = method
  req.url = url
  let resolveEnd
  const done = new Promise((r) => {
    resolveEnd = r
  })
  const res = {
    statusCode: 0,
    headers: {},
    text: '',
    setHeader(k, v) {
      this.headers[k] = v
    },
    end(text) {
      this.text = text ?? ''
      resolveEnd()
    },
  }
  await route.handler(req, res)
  await done
  return { status: res.statusCode, headers: res.headers, json: res.text === '' ? null : JSON.parse(res.text) }
}

/** 假运行时：state 是可变事实；setEnabled 按白名单行为。 */
function makeDeps(overrides = {}) {
  const enabled = new Set(['elab_run', 'elab_status'])
  const catalog = toolCatalog()
  const deps = {
    catalog: () => catalog,
    state: () => ({
      enabled: [...enabled].sort(),
      disabled: catalog.tools.map((t) => t.name).filter((n) => !enabled.has(n)).sort(),
    }),
    mode: () => 'facade',
    setEnabled(name, next) {
      if (!catalog.tools.some((t) => t.name === name)) throw new RangeError(`未知工具：${name}`)
      if (next) enabled.add(name)
      else enabled.delete(name)
    },
    mcpTools: async () => ({ ok: true, tools: [{ name: 'elab_status', description: 'MCP 总览' }] }),
    ...overrides,
  }
  return { deps, enabled }
}

test('GET：catalog / state / mcp / mode 四段齐全', async () => {
  const ctx = makeCtx()
  const { deps } = makeDeps()
  applyToolsRoute(ctx, deps, capture(ctx))
  assert.equal(ctx.routes.length, 1)
  assert.equal(ctx.routes[0].path, '/elab/tools')
  const r = await call(ctx.routes[0])
  assert.equal(r.status, 200)
  assert.equal(r.json.ok, true)
  assert.equal(r.json.mode, 'facade')
  assert.equal(r.json.catalog.counts.tools, toolCatalog().counts.tools)
  assert.deepEqual(r.json.state.enabled, ['elab_run', 'elab_status'])
  assert.equal(r.json.mcp.ok, true)
  assert.equal(r.json.mcp.tools[0].name, 'elab_status')
  assert.equal(r.headers['Cache-Control'], 'no-store')
})

test('GET：MCP 段失败（抛错 / ok=false）都只降级 mcp，其余字段照给', async () => {
  const ctx = makeCtx()
  const { deps } = makeDeps({
    mcpTools: async () => {
      throw new Error('python 不在 PATH')
    },
  })
  applyToolsRoute(ctx, deps, capture(ctx))
  const r = await call(ctx.routes[0])
  assert.equal(r.status, 200)
  assert.equal(r.json.ok, true)
  assert.equal(r.json.mcp.ok, false)
  assert.match(r.json.mcp.error, /python 不在 PATH/)
  assert.ok(r.json.catalog.tools.length > 0, 'MCP 失败不得让 DSH 面消失')
})

test('POST：开关生效并回最新 state + catalog', async () => {
  const ctx = makeCtx()
  const { deps, enabled } = makeDeps()
  applyToolsRoute(ctx, deps, capture(ctx))
  const off = await call(ctx.routes[0], { method: 'POST', body: { name: 'elab_run', enabled: false } })
  assert.equal(off.status, 200)
  assert.deepEqual(off.json.state.enabled, ['elab_status'])
  assert.equal(enabled.has('elab_run'), false)
  const on = await call(ctx.routes[0], { method: 'POST', body: { name: 'elab_run', enabled: true } })
  assert.deepEqual(on.json.state.enabled, ['elab_run', 'elab_status'])
})

test('POST：坏 JSON / 缺字段 / 未知工具 / 注册失败各有状态码，且不改状态', async () => {
  const ctx = makeCtx()
  const { deps, enabled } = makeDeps({
    setEnabled(name, next) {
      if (name === 'elab_modbus') throw new Error('宿主注册炸了')
      if (!toolCatalog().tools.some((t) => t.name === name)) throw new RangeError(`未知工具：${name}`)
      if (next) enabled.add(name)
      else enabled.delete(name)
    },
  })
  applyToolsRoute(ctx, deps, capture(ctx))

  const bad = await call(ctx.routes[0], { method: 'POST', body: '{不是 JSON' })
  assert.equal(bad.status, 400)
  assert.equal(bad.json.error.code, 'bad-json')

  const missing = await call(ctx.routes[0], { method: 'POST', body: { name: 'elab_run' } })
  assert.equal(missing.status, 400)
  assert.equal(missing.json.error.code, 'bad-request')

  const unknown = await call(ctx.routes[0], { method: 'POST', body: { name: 'elab_nope', enabled: false } })
  assert.equal(unknown.status, 400)
  assert.equal(unknown.json.error.code, 'unknown-tool')

  const failed = await call(ctx.routes[0], { method: 'POST', body: { name: 'elab_modbus', enabled: true } })
  assert.equal(failed.status, 500)
  assert.equal(failed.json.error.code, 'toggle-failed')
  assert.deepEqual([...enabled].sort(), ['elab_run', 'elab_status'], '失败不得改状态')
})

test('非 GET/POST → 405 + Allow', async () => {
  const ctx = makeCtx()
  const { deps } = makeDeps()
  applyToolsRoute(ctx, deps, capture(ctx))
  const r = await call(ctx.routes[0], { method: 'PUT' })
  assert.equal(r.status, 405)
  assert.equal(r.headers.Allow, 'GET, POST')
})

test('连接围栏：旧宿主 requestRejection 拒绝 → 403', async () => {
  const ctx = makeCtx({ connection: { requestRejection: () => ({ reason: 'untrusted' }) } })
  const { deps } = makeDeps()
  applyToolsRoute(ctx, deps, capture(ctx))
  const r = await call(ctx.routes[0])
  assert.equal(r.status, 403)
  assert.equal(r.json.error.code, 'forbidden')
})

test('连接围栏：0.3 宿主没有 requestRejection → 放行（交给传输层 authorize）', async () => {
  const ctx = makeCtx({ connection: { admit: () => true } })
  const { deps } = makeDeps()
  applyToolsRoute(ctx, deps, capture(ctx))
  const r = await call(ctx.routes[0])
  assert.equal(r.status, 200)
})

test('路由登记在 ctx.effect 上，卸载后摘掉', async () => {
  const ctx = makeCtx()
  const { deps } = makeDeps()
  const dispose = applyToolsRoute(ctx, deps, capture(ctx))
  assert.equal(ctx.effects.length, 1)
  assert.match(ctx.effects[0].label, /tools route/)
  dispose()
  assert.equal(ctx.routes.length, 0)
})
