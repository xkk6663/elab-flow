/**
 * Host 半 —— 下载出口代理（`downloadToFile` 专用）。
 *
 * 为什么单独一层：`https.get` 不读系统代理，Node 也不读 Windows「Internet 选项」。
 * 于是最典型的新机器故障是「浏览器能打开 GitHub，插件下载内核/工具链全部超时」——
 * 用户看到的是「下载失败」，实际只是没走代理。
 *
 * 解析顺序（与 curl 的习惯一致，够用就好）：
 *   ① `NO_PROXY` 命中 → 直连；
 *   ② `HTTPS_PROXY` / `https_proxy` → `ALL_PROXY` / `all_proxy` → `HTTP_PROXY` / `http_proxy`；
 *   ③ 都没有时，Windows 读注册表 `ProxyEnable` + `ProxyServer`（Clash「系统代理」只改这里）。
 *
 * 本文件只做解析与建连，不做重定向/落盘（那些留在 envpack.ts，一处一份）。
 */

import { execFileSync } from 'node:child_process'
import { request as httpRequest, type IncomingMessage, type RequestOptions } from 'node:http'
import { Agent as HttpsAgent, request as httpsRequest } from 'node:https'
import { connect as tlsConnect, type TLSSocket } from 'node:tls'
import type { Duplex } from 'node:stream'

export interface ProxySettings {
  httpProxy?: string
  httpsProxy?: string
  allProxy?: string
  noProxy?: string
}

function firstEnv(env: NodeJS.ProcessEnv, ...names: string[]): string | undefined {
  for (const name of names) {
    const value = (env[name] ?? '').trim()
    if (value.length > 0) return value
  }
  return undefined
}

export function parseProxyEnv(env: NodeJS.ProcessEnv = process.env): ProxySettings {
  return {
    httpProxy: firstEnv(env, 'HTTP_PROXY', 'http_proxy'),
    httpsProxy: firstEnv(env, 'HTTPS_PROXY', 'https_proxy'),
    allProxy: firstEnv(env, 'ALL_PROXY', 'all_proxy'),
    noProxy: firstEnv(env, 'NO_PROXY', 'no_proxy'),
  }
}

/** `NO_PROXY` 命中判定：支持 `*`、域名后缀（含前导点/通配点）与 `host:port`。 */
export function noProxyMatches(host: string, port: number, noProxy: string): boolean {
  const list = noProxy
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter((s) => s.length > 0)
  if (list.length === 0) return false
  const target = host.toLowerCase()
  for (const raw of list) {
    if (raw === '*') return true
    // Windows「绕过代理」列表里的 <local>：不带点的主机名视为本机网络。
    if (raw === '<local>') {
      if (!target.includes('.')) return true
      continue
    }
    const colon = raw.lastIndexOf(':')
    const hasPort = colon > 0 && !raw.includes(']')
    const entry = hasPort ? raw.slice(0, colon) : raw
    if (hasPort && Number(raw.slice(colon + 1)) !== port) continue
    const suffix = entry.replace(/^\*?\./, '')
    if (suffix.length === 0) continue
    if (target === suffix || target.endsWith(`.${suffix}`)) return true
  }
  return false
}

function normalizeProxy(raw: string): URL | null {
  const text = raw.trim()
  if (text.length === 0) return null
  try {
    return new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(text) ? text : `http://${text}`)
  } catch {
    return null
  }
}

/** 目标是否应走代理；`systemProxy` 是系统级兜底（Windows 注册表，可为 null）。 */
export function proxyForUrl(
  target: string | URL,
  settings: ProxySettings,
  systemProxy: string | null = null,
): URL | null {
  const url = typeof target === 'string' ? new URL(target) : target
  const port = Number(url.port || (url.protocol === 'https:' ? 443 : 80))
  if (settings.noProxy !== undefined && noProxyMatches(url.hostname, port, settings.noProxy)) return null
  const candidates =
    url.protocol === 'https:'
      ? [settings.httpsProxy, settings.allProxy, settings.httpProxy]
      : [settings.httpProxy, settings.allProxy, settings.httpsProxy]
  for (const candidate of candidates) {
    if (candidate === undefined) continue
    const parsed = normalizeProxy(candidate)
    if (parsed !== null) return parsed
  }
  return systemProxy === null ? null : normalizeProxy(systemProxy)
}

let winProxyCache: string | null | undefined

/**
 * Windows「系统代理」（Clash / v2rayN 的「系统代理」模式只写这里）。
 * 非 Windows、或注册表没开、或读取失败 → null。结果进程内缓存（下载是低频动作）。
 */
export function systemProxyWindows(): string | null {
  if (process.platform !== 'win32') return null
  if (winProxyCache !== undefined) return winProxyCache
  winProxyCache = null
  try {
    const out = execFileSync(
      'reg',
      ['query', 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'],
      { encoding: 'utf8', windowsHide: true, timeout: 5_000 },
    )
    if (!/ProxyEnable\s+REG_DWORD\s+0x1/i.test(out)) return winProxyCache
    const raw = /ProxyServer\s+REG_SZ\s+(\S+)/i.exec(out)?.[1]
    if (raw === undefined) return winProxyCache
    // 形如 `http=127.0.0.1:7890;https=127.0.0.1:7890` 或单值 `127.0.0.1:7890`
    if (raw.includes('=')) {
      const map = new Map<string, string>()
      for (const kv of raw.split(';')) {
        const [k, v] = kv.split('=')
        if (k !== undefined && v !== undefined) map.set(k.trim().toLowerCase(), v.trim())
      }
      winProxyCache = map.get('https') ?? map.get('http') ?? null
    } else {
      winProxyCache = raw.trim()
    }
  } catch {
    winProxyCache = null
  }
  return winProxyCache
}

function proxyAuthHeader(proxy: URL): Record<string, string> {
  if (proxy.username.length === 0) return {}
  const pair = `${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`
  return { 'Proxy-Authorization': `Basic ${Buffer.from(pair).toString('base64')}` }
}

/** 经 HTTP 代理 `CONNECT` 建隧道，再在隧道里做 TLS —— 即 `https-proxy-agent` 的最小实现。 */
class TunnelAgent extends HttpsAgent {
  // 注意：Node 的 strip-only 类型剥离不支持构造函数参数属性，字段必须显式声明。
  private readonly tunnelTarget: URL
  private readonly proxyUrl: URL

  constructor(target: URL, proxy: URL) {
    super({ keepAlive: false })
    this.tunnelTarget = target
    this.proxyUrl = proxy
  }

  // Node 的类型签名是 (options, callback?) => Duplex | null | undefined；
  // 异步建连时返回 undefined，由 callback 接管。
  override createConnection(
    _options: RequestOptions,
    callback?: (err: Error | null, stream: Duplex) => void,
  ): Duplex | null | undefined {
    const target = this.tunnelTarget
    const proxy = this.proxyUrl
    const host = target.hostname
    const port = Number(target.port || 443)
    const isHttpsProxy = proxy.protocol === 'https:'
    const connectReq = (isHttpsProxy ? httpsRequest : httpRequest)({
      host: proxy.hostname,
      port: Number(proxy.port || (isHttpsProxy ? 443 : 80)),
      method: 'CONNECT',
      path: `${host}:${port}`,
      headers: { Host: `${host}:${port}`, ...proxyAuthHeader(proxy) },
      timeout: 30_000,
    })
    const fail = (err: Error): void => {
      callback?.(err, undefined as unknown as Duplex)
    }
    connectReq.once('connect', (res: IncomingMessage, socket: Duplex) => {
      if (res.statusCode !== 200) {
        socket.destroy()
        fail(new Error(`代理 CONNECT 失败：HTTP ${res.statusCode}`))
        return
      }
      const tls: TLSSocket = tlsConnect({ socket, servername: host }, () => callback?.(null, tls))
      tls.once('error', fail)
    })
    connectReq.once('timeout', () => connectReq.destroy(new Error('代理连接超时')))
    connectReq.once('error', fail)
    connectReq.end()
    return undefined
  }
}

/** Windows「Internet 选项」里的绕过列表（`ProxyOverride`），转成 `NO_PROXY` 能吃的字符串。 */
export function systemNoProxyWindows(): string {
  if (process.platform !== 'win32') return ''
  try {
    const out = execFileSync(
      'reg',
      ['query', 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'],
      { encoding: 'utf8', windowsHide: true, timeout: 5_000 },
    )
    const raw = /ProxyOverride\s+REG_SZ\s+([^\r\n]+)/i.exec(out)?.[1]
    if (raw === undefined) return ''
    return raw
      .split(';')
      .map((s) => s.trim().toLowerCase())
      .filter((s) => s.length > 0)
      .join(',')
  } catch {
    return ''
  }
}

/** 目标走代理时返回隧道 agent；直连返回 undefined（`https.get` 走默认行为）。 */
export function httpsAgentFor(target: string): HttpsAgent | undefined {
  const settings = parseProxyEnv(process.env)
  // 环境变量没声明 NO_PROXY 时，沿用 Windows 的绕过列表（否则内网地址会被硬塞进代理）。
  const sysNoProxy = systemNoProxyWindows()
  const noProxy = settings.noProxy ?? (sysNoProxy.length > 0 ? sysNoProxy : undefined)
  const proxy = proxyForUrl(target, { ...settings, noProxy }, systemProxyWindows())
  if (proxy === null) return undefined
  return new TunnelAgent(new URL(target), proxy)
}
