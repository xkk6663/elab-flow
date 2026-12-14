/**
 * dsh-elab-cockpit —— Host 半入口（cordis 插件契约）。
 *
 * 暴露的 HTTP 面（全部先过 `requestRejected(ctx, req)`）：
 *   GET  /elab/host                    健康、端口、Job 状态、留存配置
 *   GET  /elab/api/discover            工程发现（会话 cwd 扫描，纯文件系统）
 *   *    /elab/api/{白名单}             转发到 cockpit 的 /api/*
 *   GET  /elab/events?run=&from=       SSE 字节级透传（保留 id 帧以支持续传）
 *   GET/POST /elab/config              设置页：读/热更新 + 持久化（P4）
 *
 * 设计红线（文档 §4.2 / §14）：
 *   - **方法白名单**，不做通配反代；
 *   - **SSE 不改写帧**（`id:` 是断线续传的唯一游标）；
 *   - 进程托管必须 `-u` + UTF-8（见 host-process.ts）；
 *   - 进程树用 Windows Job Object 终结（见 job-object.ts）。
 */

import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import type { IncomingMessage, ServerResponse } from 'node:http'

import { apply as applyHost } from './app/host-app.ts'
import { applyDiscover, type DiscoverConfig } from './adapters/kernel-http/discover-route.ts'
import { applyToolsRoute } from './adapters/kernel-http/tools-route.ts'
import { looksLikeElabRoot } from './adapters/kernel-process/host-process.ts'
import { createSerialMutexTracker } from './adapters/kernel-http/routes.ts'
import { RunArbiter } from './domain/arbiter.ts'
import { toolCatalog } from './domain/tools.ts'
import { AGENT_USAGE } from './adapters/dsh-tools/tools.ts'
import { createToolRuntime, type ToolRuntime } from './adapters/dsh-tools/tool-runtime.ts'
import { dumpMcpTools } from './adapters/env/mcp-tools.ts'
import { registerOnce, requestRejected } from './adapters/kernel-http/route-guard.ts'
import type { HostRouteConfig, HostRouteContext } from './adapters/kernel-http/routes.ts'

/** cordis 行 id（与 cordis.patch.yml 一致）。 */
export const name = 'dsh-elab-cockpit'

/** 挂载前必须就绪的服务：路由、连接准入、会话（用于解析 cwd）、工具注册面。 */
export const inject = ['webServer', 'connection', 'sessions', 'tools']

export type Config = {
  /** elab 仓库根；`auto` = 由会话 cwd 向上找。 */
  elabRoot?: string
  /** python 可执行文件；`auto` = 走 PATH 的 python。 */
  pythonPath?: string
  /** 空闲多久回收 cockpit 进程（秒）。 */
  idleKillSec?: number
  /** 发现扫描深度。 */
  discoverMaxDepth?: number
  /** 发现候选上限。 */
  discoverLimit?: number
  /** runs 保留条数。 */
  runsKeepCount?: number
  /** runs 保留天数。 */
  runsKeepDays?: number
  /** runs 总容量上限（MB）。 */
  runsMaxTotalMB?: number
  /** 清理干跑（只记日志不删）。 */
  runsCleanupDryRun?: boolean
  /** 首次打开面板时自动准备内核与工具链（默认 true；唯一不自动的是主机 Python）。 */
  autoProvision?: boolean
  /** 是否注册 `elab_*` 工具给 Agent（§250，默认 true）。 */
  autoExposeTools?: boolean
  /**
   * 已停用的工具名（设置页开关的持久化态；默认空 = 全启用）。
   * 运行时由 `adapters/dsh-tools/tool-runtime.ts` 逐工具挂/卸，热生效。
   */
  toolsDisabled?: string[]
  /** 允许 agent 写硬件/写盘（串口、适配落盘；默认 false，§6.2 规则 6）。 */
  allowAgentWrite?: boolean
  /**
   * 工具注册面（默认 facade）：
   *  - facade：只注册 14 个新工具（6 门面 + 8 细粒度）—— 上下文最省；
   *  - both：额外注册旧名别名（过渡期；别名带废弃提示）。
   */
  toolMode?: 'facade' | 'both'
}

/** 从插件行配置构造内部配置。 */
export interface ResolvedConfig {
  /** 零前置自动准备开关（同时下发到宿主半配置，供 POST /elab/bootstrap 门控）。 */
  autoProvision: boolean
  host: Partial<HostRouteConfig>
  discover: Partial<DiscoverConfig>
  tools: {
    autoExposeTools: boolean
    allowAgentWrite: boolean
    toolMode: 'facade' | 'both'
    /** 行配置里的初始停用名单（持久化文件会叠加在它之上）。 */
    disabled: string[]
  }
}

export function resolveConfig(config?: Config): ResolvedConfig {
  const retention = {
    keepCount: config?.runsKeepCount ?? 200,
    keepDays: config?.runsKeepDays ?? 14,
    maxTotalBytes: (config?.runsMaxTotalMB ?? 50) * 1024 * 1024,
    dryRun: config?.runsCleanupDryRun ?? false,
  }
  const autoProvision = config?.autoProvision ?? true
  return {
    autoProvision,
    host: {
      elabRoot: config?.elabRoot ?? 'auto',
      pythonPath: config?.pythonPath ?? 'auto',
      idleKillSec: config?.idleKillSec ?? 1800,
      retention,
      autoProvision,
    },
    discover: {
      elabRoot: config?.elabRoot ?? 'auto',
      maxDepth: config?.discoverMaxDepth ?? 3,
      limit: config?.discoverLimit ?? 50,
    },
    tools: {
      autoExposeTools: config?.autoExposeTools ?? true,
      allowAgentWrite: config?.allowAgentWrite ?? false,
      toolMode: config?.toolMode ?? 'facade',
      disabled: [...(config?.toolsDisabled ?? [])],
    },
  }
}

/** 会话 cwd 解析（与 better-sidebar 同源的降级链，但不做异步查询）。 */
function cwdResolver(ctx: HostRouteContext) {
  return (sessionId: string | undefined): string | undefined => {
    if (sessionId === undefined || sessionId === '') return undefined
    // ★ 走 ctx.get()：未 inject 的服务属性在 cordis 里是抛错访问（§15.5c）。
    const sessions = ctx.get('sessions') as HostRouteContext['sessions']
    const workingDirectory = ctx.get('workingDirectory') as HostRouteContext['workingDirectory']
    const session = sessions?.get(sessionId)
    const wd = session !== undefined ? workingDirectory?.get(session) : undefined
    if (typeof wd === 'string' && wd !== '') return wd
    const hdr = session?.header?.cwd
    if (typeof hdr === 'string' && hdr !== '') return hdr
    const def = workingDirectory?.defaultDirectory
    return typeof def === 'string' && def !== '' ? def : undefined
  }
}

/**
 * 常驻系统提示段（`@deepseek-ai/dsh-system-prompt`，可选服务）。
 *
 * 为什么放在插件里：工具注册是进程级、skill / AGENTS.md 是工作区级——
 * 新建工程没带上下文时 agent 就不知道这些工具该怎么用。这里只声明
 * 「有哪些工具、推荐顺序、纪律」，业务步骤定义仍以内核自描述为准。
 * 服务缺失（宿主未挂 dsh-system-prompt）时静默跳过，不影响其余功能。
 */
function registerAgentAnnouncement(ctx: HostRouteContext, note: () => string): () => void {
  let dispose: unknown
  try {
    const service = ctx.get('systemPrompt') as
      | { section?(entry: { name: string; order: number; text: string | (() => string) }): unknown }
      | undefined
    if (service === undefined || typeof service.section !== 'function') return () => {}
    // ★ 函数式 text：工具启停是运行时事实，每轮装配重算（停用注记绝不能静态化）
    dispose = service.section({
      name: 'plugin:elab-cockpit',
      order: 500,
      text: () => {
        const extra = note()
        return extra === '' ? AGENT_USAGE : `${AGENT_USAGE}\n${extra}`
      },
    })
  } catch {
    return () => {}
  }
  return typeof dispose === 'function' ? (dispose as () => void) : () => {}
}

export function apply(ctx: HostRouteContext, config?: Config, env?: { persistPath?: string }): () => void {
  const resolved = resolveConfig(config)
  const disposers: Array<() => void> = []

  // ① 工程发现（纯文件系统，不依赖 Python）
  const discoverCurrent = { ...resolved.discover }
  disposers.push(
    applyDiscover(ctx, {
      ...resolved.discover,
      cacheTtlMs: 30_000,
      // ★ 判据唯一真源：与宿主半 /elab/host 完全同一函数（方案 B1）
      isElabRoot: looksLikeElabRoot,
    }),
  )
  // applyDiscover 把热更新入口挂在自己的函数属性上（见 discover-route.ts）
  const discoverUpdate =
    (applyDiscover as unknown as { update?: (next: Partial<DiscoverConfig>) => void }).update ??
    (() => {})

  // ②' RunArbiter（§6.2）：同一 rootKey 同时最多 1 个 run；
  //    活性用惰性检查（/api/runs 的活动列表），不解析 SSE。
  const arbiter = new RunArbiter(async (run) => {
    try {
      const { baseUrl } = await hostController.ensureHost()
      const res = await fetch(`${baseUrl}/api/runs`, { headers: { Accept: 'application/json' } })
      if (!res.ok) return true
      const data = (await res.json()) as { active?: Array<{ id?: unknown }> }
      return Array.isArray(data.active) && data.active.some((r) => r !== null && typeof r === 'object' && (r as { id?: unknown }).id === run)
    } catch {
      return true
    }
  })
  // 串口监视互斥记账（§6.2 规则 2）
  const serialMutex = createSerialMutexTracker()

  // ② API 代理 + SSE + 进程托管 + runs 清理
  //    onRootPersisted：向导写根后热更新 + 持久化（由下方 config 控制器提供）
  let persistRoot: (dir: string) => void = () => {}
  const hostController = applyHost(ctx, {
    config: resolved.host,
    resolveCwd: cwdResolver(ctx),
    arbiter,
    serialMutex,
    onRootPersisted: (dir: string) => persistRoot(dir),
  })

  // ③ 工具运行时（热插拔）：持久化停用名单 > 行配置；register 返回精确 disposer，
  //    开关即时发 tools/change（agent 下一步的声明就变），不重启 DSH。
  const persistPath = env?.persistPath ?? join(homedir(), '.dsh', 'dsh-elab-cockpit.config.json')
  const persisted = resolvePersisted(persistPath)
  let toolRuntime: ToolRuntime | undefined
  const toolsDisabled = (): readonly string[] => toolRuntime?.state().disabled ?? []
  if (resolved.tools.autoExposeTools && ctx.tools !== undefined) {
    const toolRegister = ctx.tools.register.bind(ctx.tools) as (definition: unknown) => () => void
    toolRuntime = createToolRuntime(
      toolRegister,
      {
        ensureHost: (sessionId?: string) => hostController.ensureHost(sessionId),
        arbiter,
        allowAgentWrite: () => resolved.tools.allowAgentWrite,
        warn: (msg: string) => ctx.logger?.warn?.(msg),
        toolsDisabled,
      },
      {
        mode: resolved.tools.toolMode,
        disabled: persisted.toolsDisabled ?? resolved.tools.disabled,
      },
    )
    disposers.push(() => toolRuntime?.dispose())
  }

  // ③' 设置页配置（P4）：启动时先叠加持久化覆盖，再挂 GET/POST /elab/config
  const configController = registerConfigRoute(ctx, {
    persistPath,
    initialPatch: persisted,
    get(): ConfigPatch {
      return {
        elabRoot: hostController.current.elabRoot,
        pythonPath: hostController.current.pythonPath,
        idleKillSec: hostController.current.idleKillSec,
        discoverMaxDepth: discoverCurrent.maxDepth,
        discoverLimit: discoverCurrent.limit,
        autoProvision: hostController.current.autoProvision,
      }
    },
    apply(patch: ConfigPatch): void {
      const hostNext: Partial<HostRouteConfig> = {}
      if (patch.elabRoot !== undefined) hostNext.elabRoot = patch.elabRoot
      if (patch.pythonPath !== undefined) hostNext.pythonPath = patch.pythonPath
      if (patch.idleKillSec !== undefined) hostNext.idleKillSec = patch.idleKillSec
      if (patch.autoProvision !== undefined) hostNext.autoProvision = patch.autoProvision
      if (Object.keys(hostNext).length > 0) hostController.update(hostNext)
      const discoverNext: Partial<DiscoverConfig> = {}
      if (patch.elabRoot !== undefined) {
        discoverNext.elabRoot = patch.elabRoot
        discoverCurrent.elabRoot = patch.elabRoot
      }
      if (patch.discoverMaxDepth !== undefined) {
        discoverNext.maxDepth = patch.discoverMaxDepth
        discoverCurrent.maxDepth = patch.discoverMaxDepth
      }
      if (patch.discoverLimit !== undefined) {
        discoverNext.limit = patch.discoverLimit
        discoverCurrent.limit = patch.discoverLimit
      }
      if (Object.keys(discoverNext).length > 0) discoverUpdate(discoverNext)
      // 工具启停：外部写配置（POST /elab/config）也走同一收敛（幂等）
      if (patch.toolsDisabled !== undefined && toolRuntime !== undefined) {
        for (const name of toolRuntime.names()) {
          const want = !patch.toolsDisabled.includes(name)
          if (toolRuntime.isEnabled(name) === want) continue
          try {
            toolRuntime.setEnabled(name, want)
          } catch (error) {
            ctx.logger?.warn?.(`dsh-elab-cockpit: 工具 ${name} 启停失败（${String(error)}）`)
          }
        }
      }
    },
    warn: (msg: string) => ctx.logger?.warn?.(msg),
  })
  // 向导写根 → 与设置页保存同一路径（热更新 + 持久化）
  persistRoot = (dir: string) => configController.update({ elabRoot: dir })

  // ③'' 设置页「工具能力」数据面：GET/POST /elab/tools（目录 + 启停 + MCP 只读面）
  const resolveElabRoot = (sessionId?: string): string | undefined => {
    const configured = hostController.current.elabRoot
    if (configured !== 'auto' && configured !== '') return configured
    const cwd = cwdResolver(ctx)(sessionId)
    if (cwd === undefined) return undefined
    let cur = cwd
    for (let i = 0; i <= 6; i += 1) {
      if (looksLikeElabRoot(cur)) return cur
      const next = dirname(cur)
      if (next === cur) return undefined
      cur = next
    }
    return undefined
  }
  disposers.push(
    applyToolsRoute(ctx, {
      catalog: toolCatalog,
      state: () =>
        toolRuntime?.state() ?? {
          enabled: [],
          // 未启用工具面（autoExposeTools=false / 宿主无 tools）：全部按停用展示
          disabled: toolCatalog().tools.map((t) => t.name),
        },
      mode: () => toolRuntime?.mode ?? resolved.tools.toolMode,
      setEnabled(name: string, enabled: boolean): void {
        if (toolRuntime === undefined) {
          throw new Error('工具面未启用（autoExposeTools=false 或宿主没有 tools 服务）')
        }
        toolRuntime.setEnabled(name, enabled)
        configController.update({ toolsDisabled: toolRuntime.state().disabled })
      },
      mcpTools: async (sessionId?: string) => {
        const root = resolveElabRoot(sessionId)
        if (root === undefined) {
          return {
            ok: false,
            tools: [],
            error: '找不到 elab 仓库根（可在「配置」里指定 elab 仓库根）',
          }
        }
        return dumpMcpTools({
          servicesDir: join(root, 'services'),
          pythonPath: hostController.current.pythonPath,
        })
      },
    }),
  )

  // ④ 常驻系统提示段：让 agent 在任何工程里都知道 elab_* 工具怎么用
  //     （跨工程生效，不依赖 AGENTS.md / .agents/skills；细节走 elab_guide 按需取）
  disposers.push(registerAgentAnnouncement(ctx, () => toolRuntime?.note() ?? ''))

  return () => {
    for (const d of disposers) {
      try {
        d()
      } catch {
        /* ignore */
      }
    }
  }
}

// ── 设置页配置（P4）───────────────────────────────────────────────

type ConfigPatch = {
  elabRoot?: string
  pythonPath?: string
  idleKillSec?: number
  discoverMaxDepth?: number
  discoverLimit?: number
  autoProvision?: boolean
  /** 已停用工具名（设置页开关持久化用；空数组 = 全启用）。 */
  toolsDisabled?: string[]
}

/** 白名单 + 范围校验；返回 undefined 表示 body 里没有任何合法字段。 */
export function sanitizeConfigPatch(body: unknown): ConfigPatch | undefined {
  if (body === null || typeof body !== 'object') return undefined
  const b = body as Record<string, unknown>
  const out: ConfigPatch = {}
  if (typeof b.elabRoot === 'string' && (b.elabRoot === 'auto' || isAbsoluteLike(b.elabRoot))) out.elabRoot = b.elabRoot
  if (typeof b.pythonPath === 'string' && (b.pythonPath === 'auto' || isAbsoluteLike(b.pythonPath))) out.pythonPath = b.pythonPath
  if (typeof b.idleKillSec === 'number' && Number.isFinite(b.idleKillSec)) {
    out.idleKillSec = Math.min(86_400, Math.max(60, Math.round(b.idleKillSec)))
  }
  if (typeof b.discoverMaxDepth === 'number' && Number.isFinite(b.discoverMaxDepth)) {
    out.discoverMaxDepth = Math.min(6, Math.max(1, Math.round(b.discoverMaxDepth)))
  }
  if (typeof b.discoverLimit === 'number' && Number.isFinite(b.discoverLimit)) {
    out.discoverLimit = Math.min(500, Math.max(1, Math.round(b.discoverLimit)))
  }
  if (typeof b.autoProvision === 'boolean') out.autoProvision = b.autoProvision
  // 工具停用名单：只接受 elab_* 形状（防配置注入奇怪名字），去重后按字典序
  if (Array.isArray(b.toolsDisabled)) {
    const names = b.toolsDisabled.filter(
      (n): n is string => typeof n === 'string' && /^elab_[a-z0-9_]+$/.test(n),
    )
    out.toolsDisabled = [...new Set(names)].sort().slice(0, 128)
  }
  return Object.keys(out).length > 0 ? out : undefined
}

function isAbsoluteLike(p: string): boolean {
  return p.startsWith('/') || /^[a-zA-Z]:[/\\]/.test(p)
}

function resolvePersisted(persistPath: string): ConfigPatch {
  try {
    return sanitizeConfigPatch(JSON.parse(readFileSync(persistPath, 'utf8'))) ?? {}
  } catch {
    return {}
  }
}

/**
 * GET/POST /elab/config。POST 合法字段热更新（宿主 + 发现），并合并写入
 * 持久化文件；GET 返回当前生效值。持久化文件在启动时叠加在行配置之上。
 *
 * 返回控制器：`update(patch)` 与 POST 走同一路径（供引导向导写根复用）。
 */
function registerConfigRoute(
  ctx: HostRouteContext,
  opts: {
    persistPath: string
    initialPatch: ConfigPatch
    get(): ConfigPatch
    apply(patch: ConfigPatch): void
    warn(msg: string): void
  },
): { dispose(): void; update(patch: ConfigPatch): void } {
  // 启动：叠加持久化覆盖（文件不存在/损坏 = 首次运行，用行配置）
  if (Object.keys(opts.initialPatch).length > 0) opts.apply(opts.initialPatch)

  const respond = (res: ServerResponse, code: number, body: unknown): void => {
    const text = JSON.stringify(body)
    res.statusCode = code
    res.setHeader('Content-Type', 'application/json; charset=utf-8')
    res.setHeader('Cache-Control', 'no-store')
    res.end(text)
  }

  /** 热更新 + 合并持久化（POST 与向导写根共用）。 */
  const applyAndPersist = (patch: ConfigPatch): void => {
    opts.apply(patch)
    try {
      const merged = { ...resolvePersisted(opts.persistPath), ...patch }
      mkdirSync(join(opts.persistPath, '..'), { recursive: true })
      writeFileSync(opts.persistPath, `${JSON.stringify(merged, null, 2)}\n`, 'utf8')
    } catch (error) {
      opts.warn(`dsh-elab-cockpit: 配置持久化失败：${String(error)}`)
    }
  }

  const dispose = registerOnce(ctx, {
    kind: 'exact',
    path: '/elab/config',
    handler: async (req: IncomingMessage, res: ServerResponse) => {
      if (requestRejected(ctx, req)) {
        return respond(res, 403, { ok: false, error: { code: 'forbidden' } })
      }
      if (req.method === 'GET') {
        return respond(res, 200, { ok: true, config: opts.get() })
      }
      if (req.method !== 'POST') {
        res.setHeader('Allow', 'GET, POST')
        return respond(res, 405, { ok: false, error: { code: 'method-not-allowed' } })
      }
      let body: unknown
      try {
        body = JSON.parse(await readBody(req))
      } catch {
        return respond(res, 400, { ok: false, error: { code: 'bad-json' } })
      }
      const patch = sanitizeConfigPatch(body)
      if (patch === undefined) {
        return respond(res, 400, { ok: false, error: { code: 'no-valid-fields', message: '没有可识别的配置字段' } })
      }
      applyAndPersist(patch)
      return respond(res, 200, { ok: true, config: opts.get() })
    },
  })
  ctx.effect(() => dispose, 'dsh-elab-cockpit: config route')
  return { dispose, update: applyAndPersist }
}

function readBody(req: IncomingMessage, limit = 1 << 20): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    let size = 0
    req.on('data', (chunk: Buffer) => {
      size += chunk.length
      if (size > limit) {
        reject(new Error(`请求体超过 ${limit} 字节`))
        req.destroy()
        return
      }
      chunks.push(chunk)
    })
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })
}
