/**
 * 设置页「工具能力」数据面（`GET/POST /elab/tools`）—— 宿主 HTTP 适配器。
 *
 * 分层（§4.4）：本文件**不认识**工具实现，只把运行时状态/目录投影暴露成 JSON；
 * 运行时（`adapters/dsh-tools/tool-runtime.ts`）由 `main.ts` 组装注入 ——
 * 适配器之间不互相 import，组装只在组装根。
 *
 * 契约（客户端 `elabApi.tools()/setTool()` 与设置页共用）：
 *   GET  → { ok, catalog, state, mcp, mode }
 *   POST { name, enabled } → { ok, state }；未知工具 400、注册失败 500（状态不变）
 *
 * 纪律：写操作只改**插件进程内**注册面（热插拔），不写内核、不重启 DSH；
 *       持久化由注入的 `setEnabled` 实现自行落盘（main.ts → 配置文件）。
 */

import type { IncomingMessage, ServerResponse } from 'node:http'

import type { McpToolInfo, ToolSurfaceState } from '../../domain/icd.ts'
import type { ToolCatalog } from '../../domain/tools.ts'
import { registerOnce, requestRejected } from './route-guard.ts'
import type { HostRouteContext } from './routes.ts'

/** 路由注入依赖（实现：main.ts 组装运行时 + MCP 探针）。 */
export interface ToolsRouteDeps {
  catalog(): ToolCatalog
  state(): ToolSurfaceState
  mode(): 'facade' | 'both'
  /** 打开/关闭一个工具；未知名字抛 RangeError，注册失败抛普通 Error（状态不变）。 */
  setEnabled(name: string, enabled: boolean): void
  /** MCP 面工具清单（只读；失败降级为 ok=false + error）。 */
  mcpTools(sessionId?: string): Promise<{ ok: boolean; tools: McpToolInfo[]; error?: string }>
}

function respond(res: ServerResponse, code: number, body: unknown): void {
  const text = JSON.stringify(body)
  res.statusCode = code
  res.setHeader('Content-Type', 'application/json; charset=utf-8')
  res.setHeader('Cache-Control', 'no-store')
  res.end(text)
}

/** 有上限的 JSON 请求体读取（与 /elab/config 同纪律）。 */
function readJsonBody(req: IncomingMessage, limit = 64 * 1024): Promise<unknown> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    let size = 0
    req.on('data', (chunk: Buffer | string) => {
      // ★ 宿主若给 req 设了 encoding，chunk 会是 string —— Buffer.concat 只收 Buffer，
      //   不归一会直接抛 TypeError（表现为「提交任何开关都 400 bad-json」）。
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), 'utf8')
      size += buf.length
      if (size > limit) {
        reject(new Error(`请求体超过 ${limit} 字节`))
        req.destroy()
        return
      }
      chunks.push(buf)
    })
    req.on('end', () => {
      try {
        const text = Buffer.concat(chunks).toString('utf8')
        resolve(text === '' ? undefined : JSON.parse(text))
      } catch (error) {
        reject(error)
      }
    })
    req.on('error', reject)
  })
}

/**
 * 挂 `GET/POST /elab/tools`。
 *
 * @returns 卸载该路由的 disposer（已登记到 ctx.effect）
 */
export function applyToolsRoute(
  ctx: HostRouteContext,
  deps: ToolsRouteDeps,
  register: typeof registerOnce = registerOnce,
): () => void {
  const dispose = register(ctx, {
    kind: 'exact',
    path: '/elab/tools',
    handler: async (req: IncomingMessage, res: ServerResponse) => {
      if (requestRejected(ctx, req)) {
        respond(res, 403, { ok: false, error: { code: 'forbidden' } })
        return
      }
      const url = new URL(req.url ?? '/elab/tools', 'http://dsh.internal')
      const sessionId = url.searchParams.get('sessionId') ?? undefined

      if (req.method === 'GET') {
        let mcp: { ok: boolean; tools: McpToolInfo[]; error?: string }
        try {
          mcp = await deps.mcpTools(sessionId)
        } catch (error) {
          mcp = { ok: false, tools: [], error: `MCP 工具清单读取失败：${String(error)}` }
        }
        respond(res, 200, {
          ok: true,
          catalog: deps.catalog(),
          state: deps.state(),
          mcp,
          mode: deps.mode(),
        })
        return
      }

      if (req.method !== 'POST') {
        res.setHeader('Allow', 'GET, POST')
        respond(res, 405, { ok: false, error: { code: 'method-not-allowed' } })
        return
      }

      let body: unknown
      try {
        body = await readJsonBody(req)
      } catch {
        respond(res, 400, { ok: false, error: { code: 'bad-json' } })
        return
      }
      const name = (body as { name?: unknown } | undefined)?.name
      const enabled = (body as { enabled?: unknown } | undefined)?.enabled
      if (typeof name !== 'string' || name === '' || typeof enabled !== 'boolean') {
        respond(res, 400, {
          ok: false,
          error: { code: 'bad-request', message: '需要 { name: string, enabled: boolean }' },
        })
        return
      }
      try {
        deps.setEnabled(name, enabled)
      } catch (error) {
        if (error instanceof RangeError) {
          respond(res, 400, { ok: false, error: { code: 'unknown-tool', message: error.message } })
          return
        }
        respond(res, 500, {
          ok: false,
          error: { code: 'toggle-failed', message: String((error as Error)?.message ?? error) },
        })
        return
      }
      respond(res, 200, { ok: true, state: deps.state(), catalog: deps.catalog() })
    },
  })
  ctx.effect(() => dispose, 'dsh-elab-cockpit: tools route')
  return dispose
}
