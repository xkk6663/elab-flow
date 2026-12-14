/**
 * Client 侧 HTTP 客户端 —— 与 Host 半 `/elab/*` 路由对话。
 *
 * 契约（Host 半 routes.ts 已实现）：
 *   GET  /elab/api/capabilities | projects | runs | plan | run-events |
 *        serial/console | serial/monitor
 *   POST /elab/api/run | cancel | serial | adapt
 *   GET  /elab/events?run=&from=        SSE
 *   GET  /elab/host                     健康
 *
 * 所有响应都是 JSON；错误统一为 `{ ok:false, error:{code,message} }`。
 *
 * ★ 响应类型全部在 domain/icd.ts（批 2：契约归 domain，本文件只留传输）。
 */

import type {
  AdaptResponse,
  AutoProvisionStatus,
  BootstrapRequest,
  BootstrapResponse,
  DiscoverResponse,
  ElabConfig,
  EnvResponse,
  HostInfo,
  PacksStatus,
  PkgJob,
  PkgVerifyResult,
  ModbusRunResult,
  ModbusStateResponse,
  PlanPreview,
  SerialAction,
  SerialBytesTail,
  SerialDecodeResult,
  SerialDecodedTail,
  SerialFramesResponse,
  SerialIssuesTail,
  SerialLogProfile,
  SerialMonitorTail,
  SerialPreviewResult,
  SerialSymbolResult,
  SerialXferResult,
  SerialWidget,
  SerialWidgetRunResult,
  SerialWidgetsDoc,
  SerialWriteResult,
  ToolsResponse,
} from '../../domain/icd.ts'
import type {
  DebugAuditResponse,
  DebugBreakpointsResponse,
  DebugControlResponse,
  DebugDisasmResponse,
  DebugEvaluateResponse,
  DebugMemoryResponse,
  DebugOpenOptions,
  DebugPeripheralsResponse,
  DebugRegistersResponse,
  DebugRegistersWriteResponse,
  DebugRtosResponse,
  DebugSourceResponse,
  DebugSessionResponse,
  DebugStackResponse,
  DebugVariablesResponse,
  DebugWatchResponse,
  DebugWriteGrantResponse,
  DebugWriteResponse,
} from '../../domain/debug.ts'

export type {
  AdaptResponse,
  DiscoverResponse,
  ElabConfig,
  HostInfo,
  InstalledPack,
  MarketPack,
  PacksStatus,
  PkgJob,
  PkgVerifyResult,
} from '../../domain/icd.ts'

export interface ApiError {
  code: string
  message: string
  hint?: string
}

/**
 * 内核返回的错误（HTTP 非 2xx）。
 *
 * `code` / `hint` 必须原样保留到 UI —— hint 常常是唯一能定位现场的一句话
 * （例：`CMSIS-DAP command mismatch. Sent 0x0 received 0x5`），丢了下游就
 * 只剩 "HTTP 503"，用户只会觉得"点了没反应"。
 */
export class ElabApiError extends Error {
  readonly code: string
  /** 内核给的人话建议（可空） */
  readonly hint: string
  /** HTTP 状态码；0 表示没拿到响应（网络层失败） */
  readonly status: number
  constructor(code: string, message: string, extra?: { hint?: string; status?: number }) {
    super(message)
    this.code = code
    this.hint = extra?.hint ?? ''
    this.status = extra?.status ?? 0
    this.name = 'ElabApiError'
  }
}

/** 取非空字符串，其余（undefined / null / 数字 / 对象）一律当没有 */
function str(v: unknown): string {
  return typeof v === 'string' && v !== '' ? v : ''
}

/**
 * 解析内核的错误体。**两种形状都要认**：
 *
 * - 通用失败 `_err()`：`{"error": "人话"}` —— `error` 是字符串
 * - 调试失败 `_debug_err()`：`{"error": "人话", "code": "debug-xxx", "message": "人话", "hint": "…"}`
 *   —— `error` 仍是字符串，`code` / `hint` 是**同级**字段，不是 `error` 的子字段
 *
 * 早期实现按 `body.error.code` 取，对这两种形状都取不到 → code 退化成
 * `http-503`、message 退化成 `HTTP 503`，hint 永久丢失。
 */
function parseApiError(body: unknown, status: number): ElabApiError {
  const b = (body ?? {}) as Record<string, unknown>
  const raw = b.error
  const nested = raw !== null && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
  const code = str(nested?.code) || str(b.code) || `http-${status}`
  const message =
    str(nested?.message) || str(raw) || str(b.message) || `HTTP ${status}`
  const hint = str(nested?.hint) || str(b.hint)
  return new ElabApiError(code, message, { hint, status })
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: { Accept: 'application/json', ...(init?.headers ?? {}) },
  })
  const text = await res.text()
  let body: unknown = null
  try {
    body = text === '' ? null : JSON.parse(text)
  } catch {
    throw new ElabApiError('bad-json', `${path} 返回了非 JSON（HTTP ${res.status}）：${text.slice(0, 200)}`)
  }
  if (!res.ok) {
    throw parseApiError(body, res.status)
  }
  return body as T
}

function post<T>(path: string, payload: unknown, headers?: Record<string, string>): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(headers ?? {}) },
    body: JSON.stringify(payload),
  })
}

function del<T>(path: string, payload: unknown, headers?: Record<string, string>): Promise<T> {
  return request<T>(path, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json', ...(headers ?? {}) },
    body: JSON.stringify(payload),
  })
}

/**
 * 附加 `sessionId` 查询参数 —— Host 半据此解析会话 cwd → elab 仓库根。
 * ★ /elab/host 与 /elab/api/* 都要带：进程首次 ensureHost 时用哪个仓库根，
 *   取决于第一个触发请求的会话（2026-10-26 实测：不带 sessionId 时
 *   auto 模式只能向上扫 DSH 进程 cwd，永远找不到仓库根 → 面板永远未就绪）。
 */
function withSession(path: string, sessionId?: string): string {
  if (sessionId === undefined || sessionId === '') return path
  return `${path}${path.includes('?') ? '&' : '?'}sessionId=${encodeURIComponent(sessionId)}`
}

/**
 * 追加**调试会话** id（`debug_session`）。
 *
 * ★ 与 `withSession` 的聊天 sessionId 语义不同：那个用于路由工程目录，
 *   这个才选择 gdb 会话。两个都叫 session 是历史包袱，参数名必须区分（§3.4）。
 */
function withDebugSession(path: string, debugSession?: string): string {
  if (debugSession === undefined || debugSession === '') return path
  return `${path}${path.includes('?') ? '&' : '?'}debug_session=${encodeURIComponent(debugSession)}`
}

/** 后端契约版本；与 `EVENT_SCHEMA_VERSION` 比对，不一致显式报错而非渲染错位界面。 */
export const elabApi = {
  host: (sessionId?: string) => request<HostInfo>(withSession('/elab/host', sessionId)),
  /** 引导向导：只读环境探测（宿主半白名单执行，不 spawn 内核）。 */
  env: (sessionId?: string) => request<EnvResponse>(withSession('/elab/env', sessionId)),
  /** 引导向导：set-root / clone / install-toolchain / download-kernel（写动作，需 confirm:true）。 */
  bootstrap: (req: BootstrapRequest, sessionId?: string) =>
    post<BootstrapResponse>(withSession('/elab/bootstrap', sessionId), req),
  /** 零前置自动准备：主机侧状态快照（只读轮询，不触发动作）。 */
  bootstrapStatus: (sessionId?: string) =>
    request<{ ok: boolean; auto: AutoProvisionStatus }>(withSession('/elab/bootstrap', sessionId)),
  capabilities: (sessionId?: string) =>
    request<Record<string, unknown>>(withSession('/elab/api/capabilities', sessionId)),
  projects: (sessionId?: string) =>
    request<{ projects?: unknown[]; cards?: unknown[] }>(withSession('/elab/api/projects', sessionId)),
  runs: (sessionId?: string) =>
    request<{ runs: unknown[]; active: unknown[] }>(withSession('/elab/api/runs', sessionId)),
  runEvents: (run: string, from = 0, sessionId?: string) =>
    request<{ events: unknown[] }>(
      withSession(`/elab/api/run-events?run=${encodeURIComponent(run)}&from=${from}`, sessionId),
    ),
  /** 只读命令预览：不 spawn、不写盘。 */
  plan: (opts: { project: string; steps?: string[]; clean?: boolean; jobs?: number; sessionId?: string }) => {
    const q = new URLSearchParams({ project: opts.project })
    if (opts.steps?.length) q.set('steps', opts.steps.join(','))
    if (opts.clean) q.set('clean', '1')
    if (opts.jobs) q.set('jobs', String(opts.jobs))
    return request<PlanPreview>(withSession(`/elab/api/plan?${q.toString()}`, opts.sessionId))
  },
  startRun: (opts: { project: string; steps: string[]; clean?: boolean; jobs?: number; sessionId?: string }) =>
    post<{ run: string; project: string; steps: string[]; actor: string }>(
      withSession('/elab/api/run', opts.sessionId),
      opts,
    ),
  /** Agent 工具走这条（Host 半据 x-elab-actor 打 actor='agent'）。 */
  startRunAsAgent: (opts: { project: string; steps: string[]; clean?: boolean; sessionId?: string }) =>
    post<{ run: string }>(withSession('/elab/api/run', opts.sessionId), opts, { 'x-elab-actor': 'agent' }),
  cancel: (run: string, reason?: string, sessionId?: string) =>
    post<{ ok: boolean }>(withSession('/elab/api/cancel', sessionId), { run, reason }),
  serial: (opts: {
    project: string
    data: string
    baud?: number
    port?: string
    newline?: boolean
    hex?: boolean
    /** P1：utf8/ascii/gbk/hex；与 newline/eol 互斥由服务端 build_payload 统一裁决 */
    format?: string
    eol?: string
    encoding?: string
    sessionId?: string
  }) => post<SerialWriteResult>(withSession('/elab/api/serial', opts.sessionId), opts),
  /**
   * 只算字节、不碰串口（`dry_run`）。
   * ★ 自动识别/预览的唯一事实源在服务端；前端不在本地编码。
   */
  serialPreview: (opts: {
    project: string
    data: string
    port?: string
    baud?: number
    format?: string
    eol?: string
    encoding?: string
    sessionId?: string
  }) =>
    post<SerialPreviewResult>(withSession('/elab/api/serial', opts.sessionId), {
      ...opts,
      dry_run: true,
    }),
  /**
   * XMODEM/YMODEM 传文件：body 直接是二进制，不走 JSON/base64。
   * ★ 文件名放 header 而不是 query —— 中文/空格文件名在 query 里会被多层转义，
   *   服务端还要防目录穿越；header 由同一套 C39a 闸门校验 Origin。
   */
  serialXfer: (opts: {
    project: string
    file: Blob
    name: string
    proto?: string
    port?: string
    baud?: number
    sessionId?: string
  }) => {
    const q = new URLSearchParams({ project: opts.project })
    if (opts.port) q.set('port', opts.port)
    if (opts.baud) q.set('baud', String(opts.baud))
    return request<SerialXferResult>(
      withSession(`/elab/api/serial/xfer?${q.toString()}`, opts.sessionId), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/octet-stream',
          'X-Elab-File': opts.name,
          'X-Elab-Proto': opts.proto || 'ymodem',
        },
        body: opts.file,
      },
    )
  },
  /** 发送框定时发送：瞬态任务（不落盘），与组件共用任务引擎。 */
  serialLoop: (opts: {
    project: string
    data: string
    port?: string
    baud?: number
    format?: string
    eol?: string
    encoding?: string
    interval_ms?: number
    count?: number
    dry_run?: boolean
    sessionId?: string
  }) =>
    post<SerialWidgetRunResult>(withSession('/elab/api/serial/loop', opts.sessionId), opts),
  serialMonitor: (after = 0, sessionId?: string) =>
    request<SerialMonitorTail>(withSession(`/elab/api/serial/monitor?after=${after}`, sessionId)),
  /** P1 字节真值：增量拉取原始批次（方向/时间/序号 + base64）。 */
  serialMonitorBytes: (
    after = 0,
    opts?: { dir?: 'all' | 'rx' | 'tx'; limit?: number; sessionId?: string },
  ) => {
    const q = new URLSearchParams({ after: String(after) })
    if (opts?.dir !== undefined && opts.dir !== 'all') q.set('dir', opts.dir)
    if (opts?.limit !== undefined && opts.limit > 0) q.set('limit', String(opts.limit))
    return request<SerialBytesTail>(withSession(`/elab/api/serial/monitor/bytes?${q.toString()}`, opts?.sessionId))
  },
  /** 会话级共享解码帧（P3.5）：agent 与面板波页读同一份。 */
  serialMonitorDecoded: (after = 0, sessionId?: string) =>
    request<SerialDecodedTail>(
      withSession(`/elab/api/serial/monitor/decoded?after=${after}`, sessionId),
    ),
  /**
   * 监视会话动作（open/close/decoder/clear/pause/resume）。
   * ★ action **必须在 body 里**：服务端 POST /api/serial/monitor 读的是 body.action
   *   （此前只放 query → clear/pause/resume 全部落到 400）。
   */
  serialMonitorToggle: (
    action: SerialAction,
    opts?: {
      project?: string
      port?: string
      baud?: number
      actor?: 'human' | 'agent'
      lease_s?: number
      allow_agent_write?: boolean
      /** action=decoder：justfloat / firewater（'' = 关闭共享解码） */
      decoder?: string
      log_profile?: string
      transport?: string
      net?: Record<string, unknown>
      sessionId?: string
    },
  ) =>
    post<Record<string, unknown>>(
      withSession('/elab/api/serial/monitor', opts?.sessionId),
      { ...(opts ?? {}), action },
    ),
  /** P3 无状态协议解码（JustFloat / FireWater / 工程帧协议）。 */
  serialDecode: (opts: {
    decoder: string
    dataB64?: string
    hex?: string
    channels?: number
    project?: string
    profile?: string
    sessionId?: string
  }) =>
    post<SerialDecodeResult>(withSession('/elab/api/serial/decode', opts.sessionId), {
      decoder: opts.decoder,
      ...(opts.dataB64 !== undefined ? { data_b64: opts.dataB64 } : {}),
      ...(opts.hex !== undefined ? { hex: opts.hex } : {}),
      ...(opts.channels !== undefined ? { channels: opts.channels } : {}),
      ...(opts.project !== undefined ? { project: opts.project } : {}),
      ...(opts.profile !== undefined ? { profile: opts.profile } : {}),
    }),
  /** 工程帧协议只读投影（M5）：插件侧只选/只读，编辑在驾驶舱。 */
  serialFrames: (project: string, sessionId?: string) =>
    request<SerialFramesResponse>(
      withSession(`/elab/api/serial/frames?project=${encodeURIComponent(project)}`, sessionId),
    ),
  /** 日志诊断 profile 清单（M6）：只读，规则不写死在前端。 */
  serialLogProfiles: (project: string, sessionId?: string) =>
    request<{ profiles: SerialLogProfile[] }>(
      withSession(`/elab/api/serial/log-profiles?project=${encodeURIComponent(project)}`, sessionId),
    ),
  /** 结构化异常增量读回（M6）：after = 已收到的 issue_total。 */
  serialIssues: (after = 0, sessionId?: string) =>
    request<SerialIssuesTail>(
      withSession(`/elab/api/serial/monitor/issues?after=${after}`, sessionId),
    ),
  /** 地址 → 函数/文件:行（M6）：失败如实返回（ROM 地址标 note，不编造）。 */
  serialSymbolize: (project: string, addrs: string[], profile = '', sessionId?: string) =>
    post<SerialSymbolResult>(withSession('/elab/api/serial/symbolize', sessionId), {
      project,
      addrs,
      profile,
    }),
  /** K5 显式录制：字节写成有界 JSONL（证据，可回放）。 */
  serialCapture: (opts: {
    action: 'start' | 'stop' | 'status'
    project?: string
    maxBytes?: number
    sessionId?: string
  }) =>
    post<Record<string, unknown>>(withSession('/elab/api/serial/capture', opts.sessionId), {
      action: opts.action,
      ...(opts.project !== undefined ? { project: opts.project } : {}),
      ...(opts.maxBytes !== undefined ? { max_bytes: opts.maxBytes } : {}),
    }),
  serialConsole: (limit = 60, sessionId?: string) =>
    request<Record<string, unknown>>(withSession(`/elab/api/serial/console?limit=${limit}`, sessionId)),

  // ── 串口发送组件（M1/M2）：读/存/跑/轮询/取消/暂停 ─────────────
  /** GET /api/serial/widgets：工程级组件投影（含 rev / warnings / 文件级 error）。 */
  serialWidgets: (project: string, sessionId?: string) =>
    request<SerialWidgetsDoc>(
      withSession(`/elab/api/serial/widgets?project=${encodeURIComponent(project)}`, sessionId),
    ),
  /** POST /api/serial/widgets action=save：rev 不匹配 → 409（调用方重读后再存）。 */
  serialWidgetSave: (opts: {
    project: string
    rev: number
    widget: SerialWidget | Record<string, unknown>
    sessionId?: string
  }) =>
    post<SerialWidgetsDoc>(withSession('/elab/api/serial/widgets', opts.sessionId), {
      action: 'save', project: opts.project, rev: opts.rev, widget: opts.widget,
    }),
  /** POST /api/serial/widgets action=delete。 */
  serialWidgetDelete: (opts: { project: string; rev: number; id: string; sessionId?: string }) =>
    post<SerialWidgetsDoc>(withSession('/elab/api/serial/widgets', opts.sessionId), {
      action: 'delete', project: opts.project, rev: opts.rev, id: opts.id,
    }),
  /**
   * POST /api/serial/widget/run：dry_run=true 只预览；否则执行（异步任务）。
   * 返回 `state='running'` 时用 serialWidgetJob 轮询到终态。
   */
  serialWidgetRun: (opts: {
    project: string
    id: string
    params?: Record<string, unknown>
    dryRun?: boolean
    /** true = 按组件 repeat 配置周期跑（组件没配 → 400） */
    repeat?: boolean
    confirm?: boolean
    /** agent 调用时置 true（Host 半据此打 actor='agent'；人 = 默认 false） */
    agent?: boolean
    sessionId?: string
  }) =>
    post<SerialWidgetRunResult>(
      withSession('/elab/api/serial/widget/run', opts.sessionId),
      {
        project: opts.project,
        id: opts.id,
        ...(opts.params !== undefined ? { params: opts.params } : {}),
        ...(opts.dryRun === true ? { dry_run: true } : {}),
        ...(opts.repeat === true ? { repeat: true } : {}),
        ...(opts.confirm === true ? { confirm: true } : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  /** GET /api/serial/widget/job?id=：任务快照；id 缺省 = 当前未结束的任务。 */
  serialWidgetJob: (jobId = '', sessionId?: string) =>
    request<SerialWidgetRunResult>(withSession(
      `/elab/api/serial/widget/job${jobId === '' ? '' : `?id=${encodeURIComponent(jobId)}`}`,
      sessionId,
    )),
  serialWidgetCancel: (jobId: string, sessionId?: string) =>
    post<{ ok: boolean; id: string; state: string }>(
      withSession('/elab/api/serial/widget/cancel', sessionId), { id: jobId },
    ),
  serialWidgetPause: (jobId: string, paused: boolean, sessionId?: string) =>
    post<{ ok: boolean; id: string; state: string; paused?: boolean }>(
      withSession('/elab/api/serial/widget/pause', sessionId), { id: jobId, paused },
    ),

  adapt: (opts: { action: 'probe' | 'write' | 'check'; path: string; name?: string; force?: boolean; sessionId?: string }) =>
    post<AdaptResponse>(withSession('/elab/api/adapt', opts.sessionId), opts),
  setProjectProbe: (name: string, probe: string, sessionId?: string) =>
    post<{ action: string; name: string; probe: string }>(
      withSession('/elab/api/project', sessionId),
      { action: 'set_probe', name, probe },
    ),
  // ── Modbus RTU 主站（挂在串口会话上，与面板/agent 同一份字节）────────
  /**
   * GET /api/modbus/state：引擎快照 + 点表 + 增量事务流水。
   * `after` 是流水游标（只回比它新的），engine 没起来也回点表 —— 面板可以
   * 先画出"有哪些点"，再等用户点「打开主站」。
   */
  modbusState: (project: string, after = 0, sessionId?: string) => {
    const q = new URLSearchParams()
    if (project !== '') q.set('project', project)
    if (after > 0) q.set('after', String(after))
    const qs = q.toString()
    return request<ModbusStateResponse>(
      withSession(`/elab/api/modbus/state${qs === '' ? '' : `?${qs}`}`, sessionId),
    )
  },
  /** POST /api/modbus/open：建主站（复用/代开串口会话）；probe=顺手读一次设备 ID。 */
  modbusOpen: (opts: {
    project: string
    port?: string
    baud?: number
    unit_id?: number
    timeout_ms?: number
    retries?: number
    probe?: boolean
    sessionId?: string
  }) => post<{ ok: boolean; detail?: string; probe?: ModbusRunResult }>(
    withSession('/elab/api/modbus/open', opts.sessionId),
    opts,
  ),
  /** POST /api/modbus/close：关主站（串口会话按会话策略保留/释放）。 */
  modbusClose: (sessionId?: string) =>
    post<{ ok: boolean }>(withSession('/elab/api/modbus/close', sessionId), {}),
  /** POST /api/modbus/start：按点表分组起轮询；groups 缺省用点表里的组。 */
  modbusStart: (groups?: string[], sessionId?: string) =>
    post<{ ok: boolean; groups?: string[] }>(withSession('/elab/api/modbus/start', sessionId), {
      ...(groups === undefined ? {} : { groups }),
    }),
  modbusStop: (sessionId?: string) =>
    post<{ ok: boolean }>(withSession('/elab/api/modbus/stop', sessionId), {}),
  /** POST /api/modbus/read：单次读（FC01/02/03/04）。 */
  modbusRead: (opts: {
    project?: string
    fc: number
    address: number
    count: number
    unit_id?: number
    sessionId?: string
  }) => post<ModbusRunResult>(withSession('/elab/api/modbus/read', opts.sessionId), opts),
  /**
   * POST /api/modbus/write：单次写（FC05/06/0F/10）。
   * ★ 面板侧必须**先弹确认**；内核还要求 `confirm: true` 才肯发。
   */
  modbusWrite: (opts: {
    project?: string
    fc: number
    address: number
    value?: number
    values?: number[]
    unit_id?: number
    broadcast?: boolean
    sessionId?: string
  }) =>
    post<ModbusRunResult>(withSession('/elab/api/modbus/write', opts.sessionId), {
      ...opts,
      confirm: true,
    }),

  discover: (sessionId?: string, refresh = false) => {
    const q = new URLSearchParams()
    if (sessionId !== undefined && sessionId !== '') q.set('sessionId', sessionId)
    if (refresh) q.set('refresh', '1')
    return request<DiscoverResponse>(`/elab/api/discover?${q.toString()}`)
  },
  /** 设置页（P4）：读/保存插件配置（宿主热更新 + 持久化） */
  getConfig: () => request<{ ok: boolean; config: ElabConfig }>('/elab/config'),
  saveConfig: (patch: Partial<ElabConfig>) =>
    post<{ ok: boolean; config: ElabConfig }>('/elab/config', patch),

  // ── 工具能力（设置页「工具能力」；Agent 工具可热插拔，MCP 面只读）────
  /**
   * GET /elab/tools：能力目录（意图组 + 注册面 + 旧名迁移表）+ 启停快照 + MCP 面。
   * ★ 目录的唯一事实源是插件进程内的 `domain/tools.ts`；这里只做传输。
   */
  tools: (sessionId?: string) => request<ToolsResponse>(withSession('/elab/tools', sessionId)),
  /** POST /elab/tools：打开/关闭一个 Agent 工具（热生效，不重启 DSH；持久化由宿主半落盘）。 */
  setTool: (name: string, enabled: boolean, sessionId?: string) =>
    post<Pick<ToolsResponse, 'ok' | 'state' | 'catalog'>>(
      withSession('/elab/tools', sessionId),
      { name, enabled },
    ),

  // ── 适配包 / 社区市场（工具层只渲染内核投影，逻辑全在内核）────────
  /** GET /api/packs：已装包 + （可选）市场条目。market=false 跳过市场索引读取。 */
  packs: (opts?: { market?: boolean; q?: string; sessionId?: string }) => {
    const q = new URLSearchParams()
    if (opts?.market === false) q.set('market', '0')
    if (opts?.q !== undefined && opts.q !== '') q.set('q', opts.q)
    const qs = q.toString()
    return request<PacksStatus>(withSession(`/elab/api/packs${qs === '' ? '' : `?${qs}`}`, opts?.sessionId))
  },
  /** GET /api/pkg/job：包操作任务快照（202 后 500ms 轮询）。 */
  pkgJob: (jobId: string, sessionId?: string) =>
    request<PkgJob>(withSession(`/elab/api/pkg/job?job=${encodeURIComponent(jobId)}`, sessionId)),
  /**
   * POST /api/pkg/install：**只收包名**（来源与 sha256 由内核从市场索引解析）。
   * official=true → 装本仓 `packs/official` 里的内置包（离线）。
   * 返回 202 + job（异步：git clone / 哈希 / 复制可能很久）。
   */
  pkgInstall: (opts: { name: string; official?: boolean; force?: boolean; sessionId?: string }) =>
    post<PkgJob>(withSession('/elab/api/pkg/install', opts.sessionId), {
      name: opts.name,
      ...(opts.official === true ? { official: true } : {}),
      ...(opts.force === true ? { force: true } : {}),
    }),
  pkgRemove: (opts: { name: string; sessionId?: string }) =>
    post<PkgJob>(withSession('/elab/api/pkg/remove', opts.sessionId), { name: opts.name }),
  pkgUpdate: (opts: { name?: string; force?: boolean; sessionId?: string } = {}) =>
    post<PkgJob>(withSession('/elab/api/pkg/update', opts.sessionId), {
      ...(opts.name !== undefined && opts.name !== '' ? { name: opts.name } : {}),
      ...(opts.force === true ? { force: true } : {}),
    }),
  /** verify 是同步 200（只读、快）。name 缺省 = 全部已装包。 */
  pkgVerify: (opts: { name?: string; sessionId?: string } = {}) =>
    post<{ ok: boolean; results: PkgVerifyResult[] }>(
      withSession('/elab/api/pkg/verify', opts.sessionId),
      { ...(opts.name !== undefined && opts.name !== '' ? { name: opts.name } : {}) },
    ),
  /**
   * 首次进入市场：现场遍历 GitHub 上现有 elab-pack 仓库（202 + job）。
   * 结果落本机 `.work/pkg/market-live.json`，15 分钟内 `GET /api/packs` 直接复用。
   */
  marketRefresh: (opts?: { sessionId?: string }) =>
    post<PkgJob>(withSession('/elab/api/pkg/market', opts?.sessionId), {}),
  /** activate 是同步 200：启用一套已装包 + 重生成平台 skill + 重载 Config。 */
  pkgActivate: (opts: { name: string; sessionId?: string }) =>
    post<Record<string, unknown>>(withSession('/elab/api/pkg/activate', opts.sessionId), {
      name: opts.name,
    }),

  // ── 调试会话（§6 ICD；Agent 与面板同源）──────────────────────────
  //   ★ 每个方法都接受 `debugSession`（选择哪条 gdb 会话）；
  //     `sessionId` 仍是聊天 session（路由工程目录），两者不可混用。
  debugSession: (sessionId?: string, debugSession?: string) =>
    request<DebugSessionResponse>(
      withDebugSession(withSession('/elab/api/debug/session', sessionId), debugSession),
    ),
  /**
   * 打开会话。agent=true 时带上内部头（内核据此把 owner 设为 agent，
   * 租约到点自动关闭并恢复运行）。
   */
  debugOpen: (opts: {
    project: string
    options?: DebugOpenOptions
    lease_s?: number
    allow_write?: boolean
    agent?: boolean
    sessionId?: string
  }) =>
    post<DebugSessionResponse>(
      withSession('/elab/api/debug/session', opts.sessionId),
      {
        project: opts.project,
        ...(opts.options !== undefined ? { options: opts.options } : {}),
        ...(opts.lease_s !== undefined ? { lease_s: opts.lease_s } : {}),
        ...(opts.allow_write === true ? { allow_write: true } : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  /** DELETE：关闭会话；默认 resume=true（monitor reset run）—— C36 延伸。 */
  debugClose: (opts?: { resume?: boolean; reason?: string; agent?: boolean; sessionId?: string
    debugSession?: string }) =>
    del<{ closed: boolean; resumed?: boolean; session?: string }>(
      withDebugSession(withSession('/elab/api/debug/session', opts?.sessionId), opts?.debugSession),
      {
        resume: opts?.resume !== false,
        ...(opts?.reason !== undefined ? { reason: opts.reason } : {}),
        ...(opts?.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts?.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  debugControl: (opts: {
    action: string
    addr?: string
    file?: string
    line?: number
    confirm?: boolean
    agent?: boolean
    sessionId?: string
    debugSession?: string
  }) =>
    post<DebugControlResponse>(
      withSession('/elab/api/debug/control', opts.sessionId),
      {
        action: opts.action,
        ...(opts.addr !== undefined ? { addr: opts.addr } : {}),
        ...(opts.file !== undefined ? { file: opts.file } : {}),
        ...(opts.line !== undefined ? { line: opts.line } : {}),
        ...(opts.confirm === true ? { confirm: true } : {}),
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  debugStack: (opts?: { thread?: number; sessionId?: string; debugSession?: string }) => {
    const q = new URLSearchParams()
    if (opts?.thread !== undefined) q.set('thread', String(opts.thread))
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    const qs = q.toString()
    return request<DebugStackResponse>(
      withSession(`/elab/api/debug/stack${qs === '' ? '' : `?${qs}`}`, opts?.sessionId),
    )
  },
  debugVariables: (opts?: {
    frame?: number
    scope?: 'locals' | 'args' | 'children'
    var?: string
    sessionId?: string
    debugSession?: string
  }) => {
    const q = new URLSearchParams()
    if (opts?.frame !== undefined) q.set('frame', String(opts.frame))
    if (opts?.scope !== undefined) q.set('scope', opts.scope)
    if (opts?.var !== undefined && opts.var !== '') q.set('var', opts.var)
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    return request<DebugVariablesResponse>(
      withSession(`/elab/api/debug/variables?${q.toString()}`, opts?.sessionId),
    )
  },
  debugRegisters: (opts?: {
    group?: string
    format?: 'natural' | 'hex'
    sessionId?: string
    debugSession?: string
  }) => {
    const q = new URLSearchParams()
    if (opts?.group !== undefined) q.set('group', opts.group)
    if (opts?.format !== undefined) q.set('format', opts.format)
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    return request<DebugRegistersResponse>(
      withSession(`/elab/api/debug/registers?${q.toString()}`, opts?.sessionId),
    )
  },
  /** 按组批量写（P3-C）：POST 到同一路径，语义由动词区分（GET=读，POST=写）。 */
  debugRegistersWrite: (opts: {
    items: Array<{ name: string; value: string }>
    confirm?: boolean
    agent?: boolean
    sessionId?: string
    debugSession?: string
  }) =>
    post<DebugRegistersWriteResponse>(
      withSession('/elab/api/debug/registers', opts.sessionId),
      {
        items: opts.items,
        confirm: opts.confirm !== false,
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  /** 源码页签（P3-A）：`file` 缺省 = 当前停止帧。 */
  debugSource: (opts?: {
    file?: string
    start?: number
    count?: number
    sessionId?: string
    debugSession?: string
  }) => {
    const q = new URLSearchParams()
    if (opts?.file !== undefined && opts.file !== '') q.set('file', opts.file)
    if (opts?.start !== undefined) q.set('start', String(opts.start))
    if (opts?.count !== undefined) q.set('count', String(opts.count))
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    const qs = q.toString()
    return request<DebugSourceResponse>(
      withSession(`/elab/api/debug/source${qs === '' ? '' : `?${qs}`}`, opts?.sessionId),
    )
  },
  debugBreakpoints: (
    opts?: {
      op?: 'list' | 'add' | 'update' | 'toggle' | 'remove'
      id?: string
      kind?: 'func' | 'addr' | 'source'
      location?: string
      condition?: string
      enabled?: boolean
      hardware?: boolean
      temporary?: boolean
      agent?: boolean
      sessionId?: string
      debugSession?: string
    },
  ) => {
    if (opts?.op === undefined || opts.op === 'list') {
      return request<DebugBreakpointsResponse>(
        withDebugSession(withSession('/elab/api/debug/breakpoints', opts?.sessionId),
          opts?.debugSession),
      )
    }
    return post<DebugBreakpointsResponse>(
      withSession('/elab/api/debug/breakpoints', opts?.sessionId),
      {
        op: opts.op,
        ...(opts.id !== undefined ? { id: opts.id } : {}),
        ...(opts.kind !== undefined ? { kind: opts.kind } : {}),
        ...(opts.location !== undefined ? { location: opts.location } : {}),
        ...(opts.condition !== undefined ? { condition: opts.condition } : {}),
        ...(opts.enabled !== undefined ? { enabled: opts.enabled } : {}),
        ...(opts.hardware === true ? { hardware: true } : {}),
        ...(opts.temporary === true ? { temporary: true } : {}),
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts?.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    )
  },
  debugMemory: (opts: { addr: string; count?: number; sessionId?: string; debugSession?: string }) => {
    const q = new URLSearchParams({ addr: opts.addr })
    if (opts.count !== undefined) q.set('count', String(opts.count))
    if (opts.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    return request<DebugMemoryResponse>(
      withSession(`/elab/api/debug/memory?${q.toString()}`, opts.sessionId),
    )
  },
  debugDisasm: (opts?: {
    addr?: string
    count?: number
    mode?: number
    sessionId?: string
    debugSession?: string
  }) => {
    const q = new URLSearchParams()
    if (opts?.addr !== undefined) q.set('addr', opts.addr)
    if (opts?.count !== undefined) q.set('count', String(opts.count))
    if (opts?.mode !== undefined) q.set('mode', String(opts.mode))
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    const qs = q.toString()
    return request<DebugDisasmResponse>(
      withSession(`/elab/api/debug/disasm${qs === '' ? '' : `?${qs}`}`, opts?.sessionId),
    )
  },
  debugEvaluate: (opts: {
    expr: string
    frame?: number
    agent?: boolean
    sessionId?: string
    debugSession?: string
  }) =>
    post<DebugEvaluateResponse>(
      withSession('/elab/api/debug/evaluate', opts.sessionId),
      {
        expr: opts.expr,
        ...(opts.frame !== undefined ? { frame: opts.frame } : {}),
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  /** 写内存/寄存器：必须 allow_write=true 的会话 + confirm=true。 */
  debugWrite: (opts: {
    target: 'memory' | 'register'
    addr?: string
    name?: string
    value: string
    confirm?: boolean
    agent?: boolean
    sessionId?: string
    debugSession?: string
  }) =>
    post<DebugWriteResponse>(
      withSession('/elab/api/debug/write', opts.sessionId),
      {
        target: opts.target,
        ...(opts.addr !== undefined ? { addr: opts.addr } : {}),
        ...(opts.name !== undefined ? { name: opts.name } : {}),
        value: opts.value,
        confirm: opts.confirm === true,
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  /** 显式授予 / 撤销写权限（授予只认人类；撤销立即生效并留审计）。 */
  debugWriteGrant: (opts: {
    allow: boolean
    reason?: string
    agent?: boolean
    sessionId?: string
    debugSession?: string
  }) =>
    post<DebugWriteGrantResponse>(
      withSession('/elab/api/debug/write-grant', opts.sessionId),
      {
        allow: opts.allow === true,
        reason: opts.reason ?? '',
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    ),
  /** 监视表达式（P1）：列表在停止态求值；写操作走 `rev` 乐观锁。 */
  debugWatch: (opts?: {
    op?: 'list' | 'add' | 'update' | 'remove'
    id?: string
    expr?: string
    format?: string
    rev?: number
    agent?: boolean
    sessionId?: string
    debugSession?: string
  }) => {
    if (opts?.op === undefined || opts.op === 'list') {
      return request<DebugWatchResponse>(
        withDebugSession(withSession('/elab/api/debug/watch', opts?.sessionId),
          opts?.debugSession),
      )
    }
    return post<DebugWatchResponse>(
      withSession('/elab/api/debug/watch', opts?.sessionId),
      {
        op: opts.op,
        ...(opts.id !== undefined ? { id: opts.id } : {}),
        ...(opts.expr !== undefined ? { expr: opts.expr } : {}),
        ...(opts.format !== undefined ? { format: opts.format } : {}),
        ...(opts.rev !== undefined ? { rev: opts.rev } : {}),
        ...(opts.debugSession !== undefined && opts.debugSession !== ''
          ? { debug_session: opts.debugSession }
          : {}),
      },
      opts.agent === true ? { 'x-elab-actor': 'agent' } : undefined,
    )
  },
  debugAudit: (opts?: { limit?: number; sessionId?: string; debugSession?: string }) => {
    const q = new URLSearchParams()
    if (opts?.limit !== undefined) q.set('limit', String(opts.limit))
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    const qs = q.toString()
    return request<DebugAuditResponse>(
      withSession(`/elab/api/debug/audit${qs === '' ? '' : `?${qs}`}`, opts?.sessionId),
    )
  },
  debugPeripherals: (opts?: {
    path?: string
    read?: boolean
    sessionId?: string
    debugSession?: string
  }) => {
    const q = new URLSearchParams()
    if (opts?.path !== undefined && opts.path !== '') q.set('path', opts.path)
    if (opts?.read === true) q.set('read', '1')
    if (opts?.debugSession !== undefined && opts.debugSession !== '') {
      q.set('debug_session', opts.debugSession)
    }
    const qs = q.toString()
    return request<DebugPeripheralsResponse>(
      withSession(`/elab/api/debug/peripherals${qs === '' ? '' : `?${qs}`}`, opts?.sessionId),
    )
  },
  debugRtos: (opts?: { sessionId?: string; debugSession?: string }) =>
    request<DebugRtosResponse>(
      withDebugSession(withSession('/elab/api/debug/rtos', opts?.sessionId), opts?.debugSession),
    ),
}
