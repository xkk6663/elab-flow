/**
 * MCP 面工具清单（设置页「工具能力」的只读一段）。
 *
 * 为什么是 spawn 而不是 import：MCP 服务器是**独立进程**（`services/elab_mcp`，
 * stdlib only，只走 loopback HTTP ICD）。插件与它不共享代码，唯一合法取数是
 * 它自己的 CLI 输出。
 *
 * 两条出口，**有先后**：
 *   1. `--dump-tools`（本次新增）：JSON（name/description/inputSchema）—— 首选；
 *   2. `--self-test`（老内核 v4.2.0 就有）：`name\tdescription` 文本 —— 回退。
 * ★ 回退不是为了好看：插件首次准备环境时按 `DEFAULT_KERNEL_VERSION` 下载**固定版本**内核，
 *   那个版本没有 `--dump-tools`；没有回退的话，发布后新装用户的 MCP 段会一直是红字。
 *   两边都是同一个 `TOOLS` 表的投影，所以条数必然一致（测试里就是这么守的）。
 *
 * 纪律：
 *  - **只读**：不 spawn 常驻 MCP 服务器，不握手，只跑一次性命令后退出；
 *  - **可降级**：python 缺失 / 仓库根不对 / 超时 → `ok=false` + `error`，
 *    设置页照常显示 DSH 面，不整页报错；
 *  - **有缓存**：结果按（python, servicesDir）缓存 60s，翻页签不重复 spawn。
 */

import { execFile } from 'node:child_process'
import { dirname } from 'node:path'

// ★ 形状归 domain（`domain/icd.ts` 的 McpToolInfo 是 GET /elab/tools 响应的一部分）；
//   本文件只负责"怎么取"，不自己再定义一份同名字段（避免两处漂移）。
export type { McpToolInfo } from '../../domain/icd.ts'
import type { McpToolInfo } from '../../domain/icd.ts'

/** 取数走的是哪条出口（设置页据此提示"老内核回退"）。 */
export type McpToolSource = 'dump-tools' | 'self-test'

export interface McpToolDump {
  ok: boolean
  tools: McpToolInfo[]
  /** 失败原因（人类可读，直接显示）。 */
  error?: string
  /** 成功时走的是哪条出口；失败时缺省。 */
  source?: McpToolSource
}

const CACHE_TTL_MS = 60_000

let cache: { key: string; at: number; value: McpToolDump } | null = null

/** 测试用：清缓存。 */
export function resetMcpToolCache(): void {
  cache = null
}

/** python 候选（配置值优先；`auto`/空 = 依次试）。 */
function pythonCandidates(explicit?: string): string[] {
  if (explicit !== undefined && explicit !== '' && explicit !== 'auto') return [explicit]
  return ['python', 'python3', 'py']
}

interface ExecResult {
  ok: boolean
  stdout: string
  stderr: string
  /** 进程层失败原因（ENOENT / 超时 / 非零退出）；成功时为空串。 */
  failure: string
}

function run(python: string, args: string[], servicesDir: string, timeoutMs: number): Promise<ExecResult> {
  return new Promise((resolve) => {
    execFile(
      python,
      args,
      {
        cwd: dirname(servicesDir),
        env: { ...process.env, PYTHONPATH: servicesDir, PYTHONIOENCODING: 'utf-8' },
        timeout: timeoutMs,
        windowsHide: true,
        maxBuffer: 4 * 1024 * 1024,
        encoding: 'utf8',
      },
      (error, stdout, stderr) => {
        if (error !== null) {
          resolve({
            ok: false,
            stdout: String(stdout ?? ''),
            stderr: String(stderr ?? ''),
            failure: `${error.message}${error.code === undefined ? '' : `（code=${String(error.code)}）`}`,
          })
          return
        }
        resolve({ ok: true, stdout: String(stdout ?? ''), stderr: String(stderr ?? ''), failure: '' })
      },
    )
  })
}

/** 解析 `--dump-tools` 的 JSON 数组（只认 name/description；inputSchema 客户端侧用）。 */
export function parseDumpJson(stdout: string): McpToolInfo[] {
  const parsed: unknown = JSON.parse(stdout)
  if (!Array.isArray(parsed)) throw new Error('输出不是数组')
  return parsed
    .filter(
      (t): t is { name: string; description?: unknown } =>
        typeof t === 'object' && t !== null && typeof (t as { name?: unknown }).name === 'string',
    )
    .map((t) => ({ name: t.name, description: typeof t.description === 'string' ? t.description : '' }))
}

/** 解析 `--self-test` 的 `name\tdescription` 行（老内核回退）。 */
export function parseSelfTest(stdout: string): McpToolInfo[] {
  const tools: McpToolInfo[] = []
  for (const line of stdout.split(/\r?\n/)) {
    const tab = line.indexOf('\t')
    if (tab <= 0) continue
    const name = line.slice(0, tab).trim()
    if (name === '') continue
    tools.push({ name, description: line.slice(tab + 1).trim() })
  }
  return tools
}

/** 一次性取工具表：先 `--dump-tools`，失败再 `--self-test`。 */
async function readTools(python: string, servicesDir: string, timeoutMs: number): Promise<McpToolDump> {
  const dump = await run(python, ['-m', 'elab_mcp.server', '--dump-tools'], servicesDir, timeoutMs)
  if (dump.ok) {
    try {
      const tools = parseDumpJson(dump.stdout)
      if (tools.length > 0) return { ok: true, tools, source: 'dump-tools' }
    } catch (parseError) {
      // 落到 self-test 再试一次；两条都挂才报最终错误
      dump.failure = `JSON 解析失败：${String(parseError)}`
    }
  }

  const selfTest = await run(python, ['-m', 'elab_mcp.server', '--self-test'], servicesDir, timeoutMs)
  if (selfTest.ok) {
    const tools = parseSelfTest(selfTest.stdout)
    if (tools.length > 0) return { ok: true, tools, source: 'self-test' }
  }

  const detail = (dump.stderr.trim() || dump.failure || '未知原因').slice(0, 300)
  return { ok: false, tools: [], error: `MCP 工具清单读取失败：${detail}` }
}

/** 解释器根本不存在（换下一个候选）？只看进程层失败，不看 Python 自己的报错。 */
function isMissingInterpreter(failure: string): boolean {
  return /ENOENT|not found|不是内部或外部命令/i.test(failure)
}

/**
 * 取 MCP 面工具清单（一次性命令 + 60s 缓存）。
 *
 * @param opts.servicesDir `<elabRoot>/services`（PYTHONPATH 指向它才能 `-m elab_mcp.server`）
 * @param opts.pythonPath 插件配置的 python；`auto` = 试 python/python3/py
 */
export async function dumpMcpTools(opts: {
  servicesDir: string
  pythonPath?: string
  timeoutMs?: number
}): Promise<McpToolDump> {
  const timeoutMs = opts.timeoutMs ?? 8_000
  const key = `${opts.pythonPath ?? 'auto'}|${opts.servicesDir}`
  if (cache !== null && cache.key === key && Date.now() - cache.at < CACHE_TTL_MS) return cache.value

  let last: McpToolDump = { ok: false, tools: [], error: '未找到可用的 python' }
  for (const python of pythonCandidates(opts.pythonPath)) {
    last = await readTools(python, opts.servicesDir, timeoutMs)
    if (last.ok) break
    // ENOENT（解释器不存在）才换下一个；其余失败（模块缺失/语法错/超时）直接报
    if (!isMissingInterpreter(last.error ?? '')) break
  }
  cache = { key, at: Date.now(), value: last }
  return last
}
