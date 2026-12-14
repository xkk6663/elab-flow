/**
 * MCP 面工具清单（`python -m elab_mcp.server --dump-tools` / 回退 `--self-test`）门禁。
 *
 * 守四件事：
 *  1. **可降级**：解释器不在 / 仓库根不对 → `ok=false` + 人话 error，设置页照常显示 DSH 面；
 *  2. **有缓存**：同 (python, servicesDir) 60s 内不重复 spawn（翻页签不该反复拉进程）；
 *  3. **真机可跑**：本机有 python + 仓库在位时，dump 出来的就是 MCP 服务器的 TOOLS 投影
 *     （name/description 齐、且与 `--self-test` 的条数一致 —— 事实源唯一）；
 *  4. **老内核回退**：内核没有 `--dump-tools`（插件按固定版本下载的内核就是）时，
 *     改读 `--self-test` 文本表，`source='self-test'`。
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { dumpMcpTools, parseDumpJson, parseSelfTest, resetMcpToolCache } from '../src/adapters/env/mcp-tools.ts'

const SERVICES = fileURLToPath(new URL('../../../services', import.meta.url))

function pythonAvailable() {
  for (const bin of ['python', 'python3', 'py']) {
    try {
      execFileSync(bin, ['-c', 'print(1)'], { stdio: 'ignore', timeout: 10_000 })
      return bin
    } catch {
      /* 试下一个 */
    }
  }
  return null
}

test('降级：解释器不存在 → ok=false + 人话 error，不抛', async () => {
  resetMcpToolCache()
  const r = await dumpMcpTools({ servicesDir: SERVICES, pythonPath: 'definitely-not-a-python-xyz' })
  assert.equal(r.ok, false)
  assert.deepEqual(r.tools, [])
  assert.match(r.error ?? '', /MCP 工具清单读取失败/)
})

test('缓存：同 key 复用同一结果；reset 后重新取', async () => {
  resetMcpToolCache()
  const a = await dumpMcpTools({ servicesDir: SERVICES, pythonPath: 'definitely-not-a-python-xyz' })
  const b = await dumpMcpTools({ servicesDir: SERVICES, pythonPath: 'definitely-not-a-python-xyz' })
  assert.equal(a, b, '同 key 必须命中缓存（同一引用）')
  resetMcpToolCache()
  const c = await dumpMcpTools({ servicesDir: SERVICES, pythonPath: 'definitely-not-a-python-xyz' })
  assert.notEqual(a, c, 'reset 后必须重新取')
})

const python = pythonAvailable()
const canDump = python !== null && existsSync(SERVICES)

test('真机：--dump-tools 输出即 MCP 工具表（与 --self-test 条数一致）', { skip: canDump ? false : '本机没有 python 或仓库 services 不在位' }, async () => {
  resetMcpToolCache()
  const r = await dumpMcpTools({ servicesDir: SERVICES, timeoutMs: 30_000 })
  assert.equal(r.ok, true, `dump 失败：${r.error ?? ''}`)
  assert.ok(r.tools.length > 0)
  for (const t of r.tools) {
    assert.equal(typeof t.name, 'string')
    assert.ok(t.name.startsWith('elab_'), `MCP 工具名应带 elab_ 前缀：${t.name}`)
    assert.equal(typeof t.description, 'string')
  }
  // 与 --self-test（同一 TOOLS 表的另一出口）条数必须一致 —— 证明 dump 没有自造事实源
  const selfTest = execFileSync(python, ['-m', 'elab_mcp.server', '--self-test'], {
    cwd: fileURLToPath(new URL('../../..', import.meta.url)),
    env: { ...process.env, PYTHONPATH: SERVICES, PYTHONIOENCODING: 'utf-8' },
    encoding: 'utf8',
    timeout: 30_000,
  })
  const lines = selfTest.split('\n').filter((l) => l.includes('\t'))
  assert.equal(r.tools.length, lines.length, 'dump-tools 与 self-test 必须同源同条数')
  assert.equal(r.source, 'dump-tools', '新内核应走 --dump-tools 出口')
})

test('解析：dump JSON 与 self-test 文本各认各的形状', () => {
  const json = parseDumpJson('[{"name":"elab_status","description":"总览","inputSchema":{}},{"name":"elab_run"}]')
  assert.deepEqual(json, [
    { name: 'elab_status', description: '总览' },
    { name: 'elab_run', description: '' },
  ])
  assert.throws(() => parseDumpJson('{"not":"array"}'), /不是数组/)

  const tsv = parseSelfTest('elab_status\t总览\r\nelab_run\t跑闭环\n没有制表符的行\n\t空名\n')
  assert.deepEqual(tsv, [
    { name: 'elab_status', description: '总览' },
    { name: 'elab_run', description: '跑闭环' },
  ])
})

/**
 * 回退：老内核（插件按 DEFAULT_KERNEL_VERSION 下载的固定版本）**没有** `--dump-tools`。
 * 造一个只认 `--self-test` 的假 elab_mcp，验证仍然拿得到工具表（否则发布后新装用户
 * 的 MCP 段会一直是红字）。
 */
test('回退：内核没有 --dump-tools 时改读 --self-test（source=self-test）', { skip: python === null ? '本机没有 python' : false }, async () => {
  const root = mkdtempSync(join(tmpdir(), 'elab-mcp-old-'))
  const pkg = join(root, 'elab_mcp')
  mkdirSync(pkg, { recursive: true })
  writeFileSync(join(pkg, '__init__.py'), '', 'utf8')
  writeFileSync(
    join(pkg, 'server.py'),
    [
      'import sys',
      "if '--dump-tools' in sys.argv:",
      "    sys.stderr.write('server.py: error: unrecognized arguments: --dump-tools\\n')",
      '    raise SystemExit(2)',
      "for name, desc in (('elab_status', '总览'), ('elab_run', '跑闭环')):",
      '    print(f"{name}\\t{desc}")',
      '',
    ].join('\n'),
    'utf8',
  )
  try {
    resetMcpToolCache()
    // servicesDir 的语义是「PYTHONPATH 指向它、cwd 取它的父目录」—— 直接给 root 即可
    const r = await dumpMcpTools({ servicesDir: root, timeoutMs: 30_000 })
    assert.equal(r.ok, true, `回退失败：${r.error ?? ''}`)
    assert.equal(r.source, 'self-test')
    assert.deepEqual(r.tools, [
      { name: 'elab_status', description: '总览' },
      { name: 'elab_run', description: '跑闭环' },
    ])
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})
