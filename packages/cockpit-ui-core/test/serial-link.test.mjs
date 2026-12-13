/**
 * `serial-link.ts`：断开态原因码判定 —— 两侧（WebUI / DSH 面板）共用这一份。
 *
 * 这张表就是"什么情况说什么话"的合同：改文案要过这里，改判据更要过这里。
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { LINK_TEXT, linkReasonOf } from '../src/serial-link.ts'

test('还连着（active=true）→ 没有断开态，即便快照里有历史错误', () => {
  assert.equal(linkReasonOf({ error: 'boom' }, true), null)
})

test('从没开过（snap 为空）→ null（未启动，不是断开）', () => {
  assert.equal(linkReasonOf(null, false), null)
  assert.equal(linkReasonOf(undefined, false), null)
})

test('判据表：state / error / 兜底', () => {
  const cases = [
    [{ state: 'reconnecting' }, 'port-lost'],
    [{ state: 'suspended' }, 'run-preempted'],
    [{ error: 'lease_expired' }, 'lease-expired'],
    [{ error: 'other' }, 'port-lost'],
    [{ last_error: 'cable-unplugged' }, 'port-lost'],
    [{}, 'closed'],
    [{ state: 'running' }, 'closed'],
  ]
  for (const [snap, want] of cases) {
    assert.equal(linkReasonOf(snap, false), want, `snap=${JSON.stringify(snap)}`)
  }
})

test('优先级：state 先于 error（租约到期同时被标 suspended 时说"让出"）', () => {
  assert.equal(linkReasonOf({ state: 'suspended', error: 'lease_expired' }, false), 'run-preempted')
})

test('每个原因码都有非空文案（不许出现 undefined 提示）', () => {
  for (const k of ['lease-expired', 'port-lost', 'run-preempted', 'closed']) {
    assert.equal(typeof LINK_TEXT[k], 'string')
    assert.ok(LINK_TEXT[k].length > 0, `${k} 缺文案`)
  }
})
