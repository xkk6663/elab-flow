/**
 * Host 半 —— 一键环境包（下载 → 校验 → 解压 → 版本探测 → 写状态）。
 *
 * 纪律：
 *   ① **不内置二进制**：包内容物来自清单里的官方上游直链（https）；
 *   ② **校验优先**：清单有 sha256 就硬校验；没有则首次记录（TOFU）并警告；
 *   ③ **幂等**：同版本 + 同 URL 且目录在 → 直接跳过，不重复下载；
 *   ④ **不改仓库**：只落在 `~/.dsh/elab/env/<packId>/`，靠 ELAB_* 环境变量注入，
 *      内核的 elab.host.yaml 保持"一台机器的事实源"不被插件改写。
 */

import { execFile } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import { createWriteStream, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { type IncomingMessage } from 'node:http'
import { get as httpsGet } from 'node:https'
import { homedir } from 'node:os'
import { join } from 'node:path'

import AdmZip from 'adm-zip'

import {
  findPack,
  packEnv,
  packPathDirs,
  platformKey,
  type EnvPackManifest,
  type EnvPackSpec,
  type EnvToolSpec,
} from '../../domain/envpack.ts'
import { httpsAgentFor } from './proxy.ts'

/** 清单随包分发：`envpacks/manifest.json`（src 与 lib 到包根都是三级）。 */
const MANIFEST_URL = new URL('../../../envpacks/manifest.json', import.meta.url)

export function envRoot(): string {
  return join(homedir(), '.dsh', 'elab', 'env')
}

export function readManifest(): EnvPackManifest | null {
  try {
    const raw = readFileSync(MANIFEST_URL, 'utf8')
    const parsed = JSON.parse(raw) as EnvPackManifest
    if (!Array.isArray(parsed.packs)) return null
    return parsed
  } catch {
    return null
  }
}

/** 已装状态（`<packId>/pack.json`）。 */
export interface InstalledTool {
  id: string
  version: string
  /** 解压根（绝对路径）。 */
  root: string
  sourceUrl: string
  sha256: string
  /** sha256 是否来自清单（false = TOFU，首次记录）。 */
  verified: boolean
  /** 版本探测首行（探测失败时缺省）。 */
  probeVersion?: string
  warning?: string
}

export interface InstalledPackState {
  packId: string
  installedAt: number
  tools: Record<string, InstalledTool>
}

function statePath(packId: string): string {
  return join(envRoot(), packId, 'pack.json')
}

export function readInstalledPack(packId?: string): InstalledPackState | null {
  const key = packId ?? platformKey(process.platform, process.arch)
  try {
    const parsed = JSON.parse(readFileSync(statePath(key), 'utf8')) as InstalledPackState
    if (typeof parsed !== 'object' || parsed === null) return null
    return parsed
  } catch {
    return null
  }
}

/** spawn 时用：已装包要注入的环境变量 + 要前置进 PATH 的目录（无则 null）。 */
export function installedPackEnv(): { env: Record<string, string>; pathDirs: string[] } | null {
  const key = platformKey(process.platform, process.arch)
  const state = readInstalledPack(key)
  const pack = findPack(readManifest(), key)
  if (state === null || pack === null) return null
  const roots: Record<string, string> = {}
  for (const tool of pack.tools) {
    const installed = state.tools[tool.id]
    if (installed !== undefined && existsSync(installed.root)) roots[tool.id] = installed.root
  }
  if (Object.keys(roots).length === 0) return null
  return { env: packEnv(pack, roots), pathDirs: packPathDirs(pack, roots) }
}

// ── 下载 / 校验 / 解压 ────────────────────────────────────────────────

export interface DownloadResult {
  ok: boolean
  bytes?: number
  sha256?: string
  error?: string
}

function openStream(url: string, hops: number): Promise<IncomingMessage> {
  return new Promise((resolve, reject) => {
    if (hops > 5) {
      reject(new Error('重定向次数过多'))
      return
    }
    // 代理只作用于「每一次」请求（重定向目标可能是另一个域名）。
    const agent = httpsAgentFor(url)
    const req = httpsGet(
      url,
      { headers: { 'User-Agent': 'dsh-elab-cockpit-envpack' }, ...(agent === undefined ? {} : { agent }) },
      (res) => {
      const code = res.statusCode ?? 0
      if (code >= 300 && code < 400 && typeof res.headers.location === 'string') {
        res.resume()
        resolve(openStream(new URL(res.headers.location, url).toString(), hops + 1))
        return
      }
      if (code !== 200) {
        res.resume()
        reject(new Error(`HTTP ${code}（${url}）`))
        return
      }
      resolve(res)
    })
    req.setTimeout(60_000, () => req.destroy(new Error('下载超时（无数据 60s）')))
    req.on('error', reject)
  })
}

function downloadOnce(url: string, dest: string): Promise<DownloadResult> {
  return new Promise((resolve) => {
    openStream(url, 0).then((res) => {
      const hash = createHash('sha256')
      let bytes = 0
      const out = createWriteStream(dest)
      res.on('data', (chunk: Buffer) => {
        bytes += chunk.length
        hash.update(chunk)
      })
      res.on('error', (e: Error) => {
        out.destroy()
        resolve({ ok: false, error: `下载中断：${e.message}` })
      })
      res.pipe(out)
      out.on('finish', () => resolve({ ok: true, bytes, sha256: hash.digest('hex') }))
      out.on('error', (e) => resolve({ ok: false, error: `写文件失败：${e.message}` }))
    }).catch((e: unknown) => resolve({ ok: false, error: String(e instanceof Error ? e.message : e) }))
  })
}

/**
 * 下载到文件（失败重试一次）。
 *
 * 为什么要重试：经代理下载时，首个隧道建连偶尔被中间设备掐断（`aborted` / ECONNRESET），
 * 重跑一次就好 —— 这种事在网络差的机器上很常见，不该让用户看到"下载失败"再手动点重试。
 * 半截文件必须删掉：留着会让后续 sha256 校验把一个"坏文件"判成不匹配，误导排查方向。
 */
export async function downloadToFile(url: string, dest: string): Promise<DownloadResult> {
  let last: DownloadResult = { ok: false, error: '未开始下载' }
  for (let attempt = 0; attempt < 2; attempt += 1) {
    last = await downloadOnce(url, dest)
    if (last.ok) return last
    try {
      rmSync(dest, { force: true })
    } catch {
      // 删不掉就算了：下次 createWriteStream 会覆盖
    }
  }
  return last
}

/** 解压后若只有唯一顶层目录（上游归档惯例），逐层下探它作为解压根（不搬文件）。 */
export function unwrapSingleDir(dir: string): string {
  let cur = dir
  for (let i = 0; i < 3; i += 1) {
    const entries = readdirSync(cur)
    if (entries.length !== 1) break
    const only = join(cur, entries[0]!)
    if (!statSync(only).isDirectory()) break
    cur = only
  }
  return cur
}

export function probeTool(dir: string, probe: [string, ...string[]]): Promise<string | undefined> {
  return new Promise<string | undefined>((resolve) => {
    const [rel, ...args] = probe
    execFile(join(dir, rel), args, { timeout: 15_000, windowsHide: true }, (error, stdout, stderr) => {
      const text = `${String(stdout ?? '')}${String(stderr ?? '')}`.trim()
      if (error !== null && text === '') {
        resolve(undefined)
        return
      }
      resolve(text.split(/\r?\n/)[0]?.slice(0, 160))
    })
  })
}

export interface InstallProgress {
  phase: 'download' | 'verify' | 'extract' | 'probe' | 'done' | 'skip' | 'error'
  toolId: string
  message: string
}

export type InstallResult =
  | { ok: true; packId: string; state: InstalledPackState; warnings: string[] }
  | { ok: false; code: string; message: string }

/**
 * 安装当前平台的整套环境包（可重复调用：已装且版本一致的工具会被跳过）。
 */
export async function installEnvPack(
  packId: string | undefined,
  onProgress?: (p: InstallProgress) => void,
): Promise<InstallResult> {
  const manifest = readManifest()
  const key = packId ?? platformKey(process.platform, process.arch)
  const pack = findPack(manifest, key)
  if (pack === null) {
    return {
      ok: false,
      code: 'no-pack',
      message: `清单里没有当前平台的环境包（${key}）；只支持清单里列出的平台`,
    }
  }

  const warnings: string[] = []
  const prev = readInstalledPack(pack.id)
  const tools: Record<string, InstalledTool> = {}
  const base = join(envRoot(), pack.id)
  mkdirSync(base, { recursive: true })

  for (const spec of pack.tools) {
    const dest = join(base, spec.id)
    const old = prev?.tools[spec.id]
    if (
      old !== undefined &&
      old.version === spec.version &&
      old.sourceUrl === spec.url &&
      existsSync(dest)
    ) {
      tools[spec.id] = old
      onProgress?.({ phase: 'skip', toolId: spec.id, message: `${spec.label} 已是 ${spec.version}，跳过` })
      continue
    }

    onProgress?.({ phase: 'download', toolId: spec.id, message: `下载 ${spec.label}…` })
    const tmpZip = join(base, `${spec.id}-${randomUUID()}.zip`)
    const dl = await downloadToFile(spec.url, tmpZip)
    if (dl.ok === false) {
      rmSync(tmpZip, { force: true })
      return { ok: false, code: 'download-failed', message: `${spec.label} 下载失败：${dl.error ?? '未知原因'}` }
    }

    onProgress?.({ phase: 'verify', toolId: spec.id, message: `校验 ${spec.label}…` })
    const want = spec.sha256.trim().toLowerCase()
    const got = dl.sha256 ?? ''
    let verified = false
    if (want !== '') {
      if (want !== got) {
        rmSync(tmpZip, { force: true })
        return {
          ok: false,
          code: 'sha256-mismatch',
          message: `${spec.label} 校验失败：期望 ${want}，实际 ${got}`,
        }
      }
      verified = true
    } else {
      const w = `${spec.label} 未在清单声明 sha256，已按首次下载记录（${got.slice(0, 12)}…）；请核对后写回清单`
      warnings.push(w)
    }

    onProgress?.({ phase: 'extract', toolId: spec.id, message: `解压 ${spec.label}…` })
    rmSync(dest, { recursive: true, force: true })
    try {
      new AdmZip(tmpZip).extractAllTo(dest, true)
    } catch (e) {
      rmSync(tmpZip, { force: true })
      return { ok: false, code: 'extract-failed', message: `${spec.label} 解压失败：${String(e)}` }
    } finally {
      rmSync(tmpZip, { force: true })
    }
    const root = unwrapSingleDir(dest)

    let probeVersion: string | undefined
    if (spec.probe !== undefined) {
      onProgress?.({ phase: 'probe', toolId: spec.id, message: `探测 ${spec.label} 版本…` })
      probeVersion = await probeTool(root, spec.probe)
      if (probeVersion === undefined) {
        warnings.push(`${spec.label} 已解压但版本探测失败（${spec.probe[0]}）—— 可能缺运行库，编译时再确认`)
      }
    }

    tools[spec.id] = {
      id: spec.id,
      version: spec.version,
      root,
      sourceUrl: spec.url,
      sha256: got,
      verified,
      ...(probeVersion !== undefined ? { probeVersion } : {}),
    }
  }

  const state: InstalledPackState = { packId: pack.id, installedAt: Date.now(), tools }
  writeFileSync(statePath(pack.id), `${JSON.stringify(state, null, 2)}\n`, 'utf8')
  onProgress?.({ phase: 'done', toolId: '*', message: `环境包 ${pack.label} 就绪` })
  return { ok: true, packId: pack.id, state, warnings }
}

/** UI 状态：清单里有什么、装没装、PATH 会拿到什么。 */
export interface EnvPackStatus {
  platformKey: string
  packId: string | null
  label: string | null
  toolsTotal: number
  toolsInstalled: number
  sizeHintMB: number
  installedAt: number | null
  warnings: string[]
}

export function envPackStatus(): EnvPackStatus {
  const key = platformKey(process.platform, process.arch)
  const pack: EnvPackSpec | null = findPack(readManifest(), key)
  const state = readInstalledPack(key)
  const installed = pack === null || state === null
    ? 0
    : pack.tools.filter((t: EnvToolSpec) => state.tools[t.id] !== undefined).length
  return {
    platformKey: key,
    packId: pack?.id ?? null,
    label: pack?.label ?? null,
    toolsTotal: pack?.tools.length ?? 0,
    toolsInstalled: installed,
    sizeHintMB: pack === undefined || pack === null
      ? 0
      : pack.tools.reduce((n, t) => n + (t.sizeHintMB ?? 0), 0),
    installedAt: state?.installedAt ?? null,
    warnings: [],
  }
}
