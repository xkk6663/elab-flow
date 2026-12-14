/**
 * 连接准入围栏的跨版本门禁（2026-12-14 真机事故回归）。
 *
 * 背景：DSH 0.3.0-rc.2 删掉了 `ctx.connection.requestRejection`（准入前移到
 * WebServer 的 `webserver/authorize`）。插件 1.1.1 直接调用它 → handler 抛
 * `TypeError` → WebServer 兜成 **400 空响应**：面板能打开、`/elab/*` 全 400，
 * 但插件本身"看起来是加载成功的"。这一组用例锁住两种内核形状。
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { requestRejected } from '../src/adapters/kernel-http/route-guard.ts'

test('DSH 0.2：requestRejection 返回拒绝对象 → 拒绝', () => {
  const ctx = { connection: { requestRejection: () => ({ code: 'forbidden' }) } }
  assert.equal(requestRejected(ctx, {}), true)
})

test('DSH 0.2：requestRejection 放行（undefined）→ 不拒绝', () => {
  const ctx = { connection: { requestRejection: () => undefined } }
  assert.equal(requestRejected(ctx, {}), false)
})

test('DSH 0.3：connection 在但没有 requestRejection → 交给传输层放行', () => {
  // 真实 0.3 服务只剩 admit() / isTrustedRequest()；调用旧方法会 TypeError
  const ctx = { connection: { admit: () => ({ rejection: 403 }) } }
  assert.equal(requestRejected(ctx, {}), false)
})

test('宿主没有 connection 服务 → 不拒绝（headless / 无准入插件）', () => {
  assert.equal(requestRejected({}, {}), false)
})

test('旧方法自己抛错 → 失败闭合（拒绝，不因异常放行）', () => {
  const ctx = {
    connection: {
      requestRejection: () => {
        throw new Error('boom')
      },
    },
  }
  assert.equal(requestRejected(ctx, {}), true)
})

test('旧方法依赖 this：解构后仍按服务实例调用', () => {
  const connection = {
    denied: true,
    requestRejection() {
      return this.denied ? { code: 'forbidden' } : undefined
    },
  }
  assert.equal(requestRejected({ connection }, {}), true)
  connection.denied = false
  assert.equal(requestRejected({ connection }, {}), false)
})
