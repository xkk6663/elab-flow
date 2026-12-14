/**
 * 工具运行时（热插拔）门禁 —— `adapters/dsh-tools/tool-runtime.ts`。
 *
 * 守四件事：
 *  1. **初始注册面** = 契约全集 - 持久化停用名单；未知名字忽略（不因配置里的脏数据炸启动）。
 *  2. **热插拔语义**：关 = 调宿主 disposer；开 = 重新注册；幂等不重复挂；注销失败只告警。
 *  3. **失败不半态**：注册抛错时状态不变（UI 必须能回滚），未知工具名抛 RangeError。
 *  4. **agent 侧自洽**：有停用时 `note()` 给常驻提示、`agentGuidePayload` 标 enabled=false。
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { TOOL_CONTRACTS } from '../src/domain/tools.ts'
import { createToolRuntime } from '../src/adapters/dsh-tools/tool-runtime.ts'
import { agentGuidePayload } from '../src/adapters/dsh-tools/guide.ts'
import { legacyNames } from '../src/adapters/dsh-tools/legacy.ts'

/** 假宿主注册面：记录挂/卸，名字冲突抛错（与真实 ToolsService 一致）。 */
function makeHost({ failOn } = {}) {
  const mounted = new Map()
  const log = []
  return {
    mounted,
    log,
    register(definition) {
      const name = definition.name
      if (failOn !== undefined && name === failOn) throw new Error(`构造失败：${name}`)
      if (mounted.has(name)) throw new Error(`duplicate tool ${name}`)
      mounted.set(name, definition)
      log.push(`+${name}`)
      return () => {
        if (!mounted.has(name)) throw new Error(`重复注销 ${name}`)
        mounted.delete(name)
        log.push(`-${name}`)
      }
    },
  }
}

const deps = () => ({
  ensureHost: async () => ({ baseUrl: '' }),
  arbiter: {},
  allowAgentWrite: () => false,
  warn: () => {},
})

test('初始注册面 = 契约全集（facade 模式不含旧名）', () => {
  const host = makeHost()
  const rt = createToolRuntime(host.register, deps(), { mode: 'facade' })
  assert.deepEqual(rt.names(), Object.keys(TOOL_CONTRACTS).sort())
  assert.equal(host.mounted.size, Object.keys(TOOL_CONTRACTS).length)
  assert.equal(rt.note(), '', '全启用时不给 agent 任何停用注记')
  for (const name of legacyNames()) assert.equal(rt.isKnown(name), false, `facade 不应有旧名 ${name}`)
  rt.dispose()
  assert.equal(host.mounted.size, 0, 'dispose 必须卸载全部（否则插件卸载后工具残留）')
})

test('持久化停用名单生效；未知名字被忽略', () => {
  const host = makeHost()
  const rt = createToolRuntime(host.register, deps(), { mode: 'facade', disabled: ['elab_modbus', 'elab_不存在'] })
  assert.equal(rt.isEnabled('elab_modbus'), false)
  assert.equal(host.mounted.has('elab_modbus'), false)
  assert.deepEqual(rt.state().disabled, ['elab_modbus'])
  assert.match(rt.note(), /elab_modbus/)
  rt.dispose()
})

test('热插拔：关 → 调 disposer；开 → 重新注册；幂等', () => {
  const host = makeHost()
  const rt = createToolRuntime(host.register, deps(), {})
  assert.deepEqual(rt.setEnabled('elab_modbus', false), { changed: true, enabled: false })
  assert.equal(host.mounted.has('elab_modbus'), false)
  assert.deepEqual(rt.setEnabled('elab_modbus', false), { changed: false, enabled: false }, '重复关闭必须幂等')
  assert.deepEqual(rt.setEnabled('elab_modbus', true), { changed: true, enabled: true })
  assert.equal(host.mounted.has('elab_modbus'), true, '同名工具必须能重新注册')
  assert.deepEqual(rt.setEnabled('elab_modbus', true), { changed: false, enabled: true })
  rt.dispose()
})

test('未知工具名抛 RangeError，状态不变', () => {
  const host = makeHost()
  const rt = createToolRuntime(host.register, deps(), {})
  const before = host.mounted.size
  assert.throws(() => rt.setEnabled('elab_nope', false), RangeError)
  assert.equal(host.mounted.size, before)
  rt.dispose()
})

test('注册失败不改状态（UI 可回滚）；初始注册失败只告警跳过', () => {
  const warn = []
  const d = { ...deps(), warn: (m) => warn.push(m) }
  const host = makeHost({ failOn: 'elab_modbus' })
  const rt = createToolRuntime(host.register, d, {})
  // 初始注册失败 → 跳过 + 告警，其余照常
  assert.equal(rt.isEnabled('elab_modbus'), false)
  assert.ok(warn.some((m) => m.includes('elab_modbus')))
  assert.equal(rt.isEnabled('elab_run'), true)
  // 运行时重新打开仍失败 → 抛错且保持停用
  assert.throws(() => rt.setEnabled('elab_modbus', true), /构造失败/)
  assert.equal(rt.isEnabled('elab_modbus'), false)
  rt.dispose()
})

test('注销失败只告警，状态仍记为停用（不让 UI 卡在"还开着"）', () => {
  const warn = []
  const d = { ...deps(), warn: (m) => warn.push(m) }
  const mounted = new Map()
  const rt = createToolRuntime(
    (definition) => {
      mounted.set(definition.name, definition)
      return () => {
        throw new Error('宿主注销炸了')
      }
    },
    d,
    {},
  )
  rt.setEnabled('elab_modbus', false)
  assert.equal(rt.isEnabled('elab_modbus'), false)
  assert.ok(warn.some((m) => m.includes('elab_modbus')))
  rt.dispose()
})

test('both 模式：旧名别名也在注册面里（可单独开关）', () => {
  const host = makeHost()
  const rt = createToolRuntime(host.register, deps(), { mode: 'both' })
  const legacy = legacyNames().filter((n) => n !== 'elab_serial')
  for (const name of legacy) assert.equal(rt.isKnown(name), true, `both 模式应含旧名 ${name}`)
  assert.equal(rt.isEnabled('elab_build'), true)
  rt.setEnabled('elab_build', false)
  assert.equal(rt.isEnabled('elab_build'), false)
  rt.dispose()
})

test('释放后再操作抛错（防止插件卸载后又被设置页拉起来）', () => {
  const host = makeHost()
  const rt = createToolRuntime(host.register, deps(), {})
  rt.dispose()
  assert.throws(() => rt.setEnabled('elab_run', false), /已释放/)
})

test('agent 侧自洽：guide 把停用入口标 enabled=false 并给停用提示', () => {
  const payload = agentGuidePayload(undefined, ['elab_modbus'])
  assert.deepEqual(payload.disabled, ['elab_modbus'])
  assert.match(payload.disabledHint, /UNKNOWN_TOOL/)
  const modbus = payload.groups.find((g) => g.id === 'modbus')
  assert.ok(modbus, 'modbus 组应在树里')
  for (const entry of modbus.entries) assert.equal(entry.enabled, false)
  const serial = payload.groups.find((g) => g.id === 'serial')
  for (const entry of serial.entries) assert.equal(entry.enabled, undefined, '未停用的入口不加字段')
  // 全启用时不应出现 disabled 字段
  assert.equal(agentGuidePayload(undefined, []).disabled, undefined)
})

/**
 * 真机集成：把运行时接到**真实的** `@deepseek-ai/dsh-tools` ToolsService 上。
 *
 * 这是整个「热插拔」设计的地基（单测里的假宿主只能证明我们自己的记账对）：
 *   - `ctx.tools.register(def)` 必须返回**精确** disposer（卸一个不连坐别的）；
 *   - 同名工具必须能重新注册（不抛 duplicate）；
 *   - 每次挂/卸都要发 `tools/change`（宿主系统提示的 tools provider 每步重读注册面）。
 */
test('真机 ToolsService：逐工具挂/卸/重注册均发 tools/change', async (t) => {
  let Context
  let ToolsService
  try {
    ;({ Context } = await import('@deepseek-ai/cordis'))
    ToolsService = (await import('@deepseek-ai/dsh-tools')).default
  } catch (error) {
    t.skip(`宿主依赖不可用：${String(error)}`)
    return
  }

  const ctx = new Context()
  ctx.provide('systemPrompt', {
    tools: () => () => {},
    section: () => () => {},
    getSectionOrder: () => 500,
  })
  await ctx.plugin(ToolsService)
  await new Promise((r) => setTimeout(r, 200))

  let events = 0
  ctx.on('tools/change', () => {
    events += 1
  })

  const rt = createToolRuntime((definition) => ctx.tools.register(definition), deps(), {})
  const afterMount = events
  assert.ok(afterMount > 0, '初始注册应触发 tools/change')

  rt.setEnabled('elab_modbus', false)
  assert.ok(events > afterMount, '停用应触发 tools/change（agent 下一步声明即变）')
  const afterOff = events
  rt.setEnabled('elab_modbus', true)
  assert.ok(events > afterOff, '重新启用同名工具必须成功并再次发事件')

  rt.dispose()
  // 释放后再建一个运行时还能挂上（插件重载 / 新旧 fiber 并存场景）
  const rt2 = createToolRuntime((definition) => ctx.tools.register(definition), deps(), {})
  assert.equal(rt2.isEnabled('elab_modbus'), true)
  rt2.dispose()
})
