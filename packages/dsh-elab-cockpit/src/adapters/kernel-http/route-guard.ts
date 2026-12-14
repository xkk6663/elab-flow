/**
 * 路由注册的幂等守卫 —— 让 plugin 在「装新 fiber 时旧 fiber 未销毁」时不撞
 * `webserver: duplicate exact route`。
 *
 * 为什么需要（实测 2026-10-26）：
 *   `install_bundle` 的 enable 阶段会先 apply 新 fiber，再销毁旧 fiber；
 *   两者短暂并存时，第二次 `webServer.register({path:'/elab/api/discover'})`
 *   直接抛 `duplicate exact route`，于是整行 activate 失败，
 *   插件从未真正生效（连带 Client 半也不加载）。
 *
 * ★ 状态挂在 ctx 上（WeakMap），不是模块级 Set。
 *   教训：先写成模块级 Set 时，同进程内第二个 ctx（或单测里的第二个假 ctx）
 *   会被误判为"已注册"而整个跳过，导致 routes 数组为空、10 个用例齐刷失败。
 *   隔离粒度必须是"每个 ctx 一份"，因为路由本就挂在那个 ctx 的 webServer 上。
 */

interface Entry {
  dispose: () => void
  refs: number
}

const perContext = new WeakMap<object, Map<string, Entry>>()

function keyOf(kind: string, path: string): string {
  return `${kind}:${path}`
}

function tableOf(ctx: object): Map<string, Entry> {
  let t = perContext.get(ctx)
  if (t === undefined) {
    t = new Map()
    perContext.set(ctx, t)
  }
  return t
}

export interface RouteLike<Req = unknown, Res = unknown> {
  kind: 'exact' | 'prefix'
  path: string
  handler: (req: Req, res: Res) => void | Promise<void>
}

export interface RegistrationHost<Req = unknown, Res = unknown> {
  webServer: {
    register(route: RouteLike<Req, Res>): () => void
  }
  logger?: { warn?(msg: string): void }
}

/**
 * 连接准入围栏（跨 DSH 版本，2026-12-14 实测）。
 *
 * - **DSH 0.2.x**：`ctx.connection.requestRejection(req)` 是插件侧同步围栏，
 *   返回非 `undefined` 即拒绝（本插件 1.1.x 起一直这么写）。
 * - **DSH 0.3.0+**：该方法**已删除**（整包 `@deepseek-ai/dsh-client-connection`
 *   只剩 `admit()` / `isTrustedRequest()`），准入前移到传输层：WebServer 在调用
 *   handler 之前先跑 `webserver/authorize`，没有 `auth` 字段的路由默认策略是
 *   `required` —— Host/Origin 围栏（403）与凭据校验（401/503）都在那里完成。
 *
 * ★ 症状（0.3.0-rc.2 真机）：直接写 `ctx.connection?.requestRejection(req)`
 *   会在 handler 里抛 `TypeError: ... is not a function`，被 WebServer 兜成
 *   **400 空响应** —— 表现为「面板打得开、/elab/* 全部 400」，而不是加载失败。
 *
 * 所以：有旧方法就走旧方法（0.2 内核仍受同一份保护），没有就交给宿主传输层，
 * 这里放行。旧方法自己抛错时**拒绝**（失败闭合，不因异常放行）。
 */
export interface ConnectionFenceHost {
  connection?: { requestRejection?(req: unknown): unknown }
}

export function requestRejected(ctx: ConnectionFenceHost, req: unknown): boolean {
  const connection = ctx.connection
  if (connection === undefined) return false
  const reject = connection.requestRejection
  if (typeof reject !== 'function') return false // 0.3.0+：传输层已 authorize
  try {
    return reject.call(connection, req) !== undefined
  } catch {
    return true
  }
}

/**
 * 幂等注册：同一 ctx 上同一 (kind, path) 只真正注册一次。
 *
 * 引用计数：多个持有者（新旧 fiber）都调用时，只有最后一个释放才真正移除路由。
 */
export function registerOnce<Req = unknown, Res = unknown>(
  ctx: RegistrationHost<Req, Res>,
  route: RouteLike<Req, Res>,
): () => void {
  const key = keyOf(route.kind, route.path)
  const table = tableOf(ctx)
  const existing = table.get(key)

  if (existing !== undefined) {
    existing.refs += 1
    let released = false
    return () => {
      if (released) return
      released = true
      existing.refs -= 1
      if (existing.refs <= 0) {
        table.delete(key)
        try {
          existing.dispose()
        } catch {
          /* ignore */
        }
      }
    }
  }

  let dispose: () => void
  try {
    dispose = ctx.webServer.register(route)
  } catch (error) {
    const msg = String(error)
    if (msg.includes('duplicate')) {
      // 宿主里已有同名路由（别的插件或更早的实例占着）：让出，不阻断其余部分。
      ctx.logger?.warn?.(`dsh-elab-cockpit: route ${key} 已被占用，跳过`)
      return () => undefined
    }
    throw error
  }

  const entry: Entry = { dispose, refs: 1 }
  table.set(key, entry)
  let released = false
  return () => {
    if (released) return
    released = true
    entry.refs -= 1
    if (entry.refs <= 0) {
      table.delete(key)
      try {
        dispose()
      } catch {
        /* ignore */
      }
    }
  }
}

/** 当前 ctx 上已注册的路由（诊断用）。 */
export function registeredRoutes(ctx: object): string[] {
  const t = perContext.get(ctx)
  return t === undefined ? [] : [...t.keys()]
}
