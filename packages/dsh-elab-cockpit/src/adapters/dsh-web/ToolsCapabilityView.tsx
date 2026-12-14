/**
 * 工具能力视图（设置页「工具能力」小页签的内容）—— **纯展示，零取数**。
 *
 * 分层（§4.4）：本文件是 dsh-web 的叶组件，只吃 props：
 *   - 数据由 `SettingsSection`（设置叶组件，合法持有 icd-client）取 `GET /elab/tools`；
 *   - 开关由 `SettingsSection` 走 `POST /elab/tools`（宿主半热插拔 + 持久化）。
 * 所以这里**不 import icd-client**（跨适配器 import 只允许在白名单里的组装点）。
 *
 * 呈现三段：
 *   ① Agent 工具（DSH 工具注册面）—— 可热插拔，逐工具开关，下一步 agent 声明即变；
 *   ② MCP 面工具 —— 独立 stdio 进程，只读展示（握手时取工具表，不能逐工具热插拔）；
 *   ③ 旧工具名迁移表 —— 折叠，老脚本/老记忆里的名字靠它自纠。
 *
 * 全部走 --elab-* 令牌（§5.5.4 硬规则：无字面色值、无宿主令牌直读）。
 */
import React, { useState } from 'react'
import type { ReactNode } from 'react'

import type { ToolsResponse } from '../../domain/icd.ts'
import type { ToolCallKind, ToolCatalogTool } from '../../domain/tools.ts'

export interface ToolsCapabilityViewProps {
  /** GET /elab/tools 的响应；null = 还没读到。 */
  data: ToolsResponse | null
  loading: boolean
  /** 读取失败原因（人类可读，直接显示）。 */
  error: string | null
  /** 正在切换的工具名（禁用该行开关，避免连点）。 */
  pending: string | null
  /** 切换失败/成功提示。 */
  notice: string | null
  onToggle(name: string, enabled: boolean): void
  onReload(): void
}

const KIND_LABEL: Record<ToolCallKind, string> = {
  read: '只读',
  execute: '执行',
  edit: '改配置',
}

const KIND_COLOR: Record<ToolCallKind, string> = {
  read: 'var(--elab-fg-secondary)',
  execute: 'var(--elab-status-run)',
  edit: 'var(--elab-accent)',
}

const badgeStyle: React.CSSProperties = {
  flex: '0 0 auto',
  padding: '0 6px',
  fontSize: 'var(--elab-fs-xs)',
  lineHeight: '18px',
  borderRadius: 'var(--elab-radius-sm)',
  border: '1px solid var(--elab-border)',
}

const nameStyle: React.CSSProperties = {
  fontFamily: 'var(--elab-font-mono)',
  fontSize: 'var(--elab-fs-sm)',
  color: 'var(--elab-fg-primary)',
}

const hintStyle: React.CSSProperties = {
  fontSize: 'var(--elab-fs-xs)',
  color: 'var(--elab-fg-muted)',
  lineHeight: 1.7,
}

const sectionStyle: React.CSSProperties = {
  marginTop: 'var(--elab-space-3)',
  borderTop: '1px solid var(--elab-border)',
  paddingTop: 'var(--elab-space-2)',
}

/** 计数行：注册工具 / 意图组 / 门面动作 / 当前启用。 */
function Counts({ data }: { data: ToolsResponse }): ReactNode {
  const { counts } = data.catalog
  const enabled = data.state.enabled.length
  return (
    <div style={{ ...hintStyle, marginBottom: 'var(--elab-space-2)' }}>
      {`注册工具 ${counts.tools} 个 · 意图组 ${counts.groups} 组 · 门面动作 ${counts.actions} 个 · 当前启用 ${enabled}/${counts.tools}`}
      {data.mode === 'both' ? ' · 兼容模式（含旧名别名）' : ''}
    </div>
  )
}

/** 单个工具行：开关 + 摘要 + 展开看参数/动作/入口示例。 */
function ToolRow(props: {
  tool: ToolCatalogTool
  enabled: boolean
  busy: boolean
  open: boolean
  onToggleOpen(): void
  onToggle(enabled: boolean): void
  entries: ReadonlyArray<{ action?: string; use: string; synonyms: readonly string[]; example: string }>
}): ReactNode {
  const { tool, enabled, busy, open } = props
  return (
    <div
      style={{
        padding: 'var(--elab-space-1) 0',
        borderBottom: '1px dashed var(--elab-border)',
        opacity: enabled ? 1 : 0.62,
      }}
    >
      <div style={{ display: 'flex', gap: 'var(--elab-space-2)', alignItems: 'center' }}>
        <input
          type="checkbox"
          checked={enabled}
          disabled={busy}
          onChange={(e: any) => props.onToggle(Boolean(e.currentTarget.checked))}
          aria-label={`启用工具 ${tool.name}`}
          style={{ accentColor: 'var(--elab-accent)', cursor: busy ? 'wait' : 'pointer' }}
        />
        <span style={nameStyle}>{tool.name}</span>
        <span style={{ ...badgeStyle, color: KIND_COLOR[tool.kind] }}>{KIND_LABEL[tool.kind]}</span>
        {tool.actions.length > 0 ? (
          <span style={{ ...badgeStyle, color: 'var(--elab-fg-muted)' }}>{`${tool.actions.length} 动作`}</span>
        ) : null}
        <span style={{ flex: '1 1 auto', minWidth: 0, fontSize: 'var(--elab-fs-xs)', color: 'var(--elab-fg-secondary)' }}>
          {tool.summary}
        </span>
        <button
          onClick={props.onToggleOpen}
          aria-expanded={open}
          style={{
            flex: '0 0 auto',
            padding: '0 6px',
            fontSize: 'var(--elab-fs-xs)',
            borderRadius: 'var(--elab-radius-sm)',
            border: '1px solid var(--elab-border)',
            background: 'transparent',
            color: 'var(--elab-fg-secondary)',
            cursor: 'pointer',
          }}
        >
          {open ? '收起' : '详情'}
        </button>
      </div>

      {open ? (
        <div style={{ paddingLeft: 'var(--elab-space-4)', marginTop: 'var(--elab-space-1)' }}>
          {tool.actions.length > 0 ? (
            <div style={hintStyle}>{`动作：${tool.actions.join(' / ')}`}</div>
          ) : null}
          {tool.params.length > 0 ? (
            <div style={hintStyle}>
              {'参数：'}
              {tool.params
                .map((p) => `${p.name}${p.required ? '*' : ''}:${p.type}`)
                .join('、')}
            </div>
          ) : (
            <div style={hintStyle}>{'参数：无'}</div>
          )}
          {props.entries.map((e) => (
            <div key={`${tool.name}:${e.action ?? '-'}`} style={hintStyle}>
              {`· ${e.action === undefined ? '' : `action=${e.action} → `}${e.use}`}
              <br />
              {`  例：${e.example}`}
              {e.synonyms.length > 0 ? <br /> : null}
              {e.synonyms.length > 0 ? `  口语：${e.synonyms.join('、')}` : null}
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}

/** MCP 面（只读）：独立 stdio 进程，不能逐工具热插拔 —— 这里只说清楚为什么。 */
function McpSection({ mcp }: { mcp: ToolsResponse['mcp'] }): ReactNode {
  return (
    <div style={sectionStyle}>
      <div style={{ fontWeight: 600, marginBottom: 'var(--elab-space-1)' }}>
        {`MCP 面工具（只读 · ${mcp.tools.length} 个）`}
      </div>
      <div style={hintStyle}>
        {'MCP 服务器是独立 stdio 进程，工具表在握手时一次性取得 —— 只能在宿主 MCP 配置里整体启停，不支持逐工具热插拔。'}
      </div>
      {mcp.ok ? null : (
        <div style={{ ...hintStyle, color: 'var(--elab-status-run)' }}>
          {`未读到 MCP 工具清单：${mcp.error ?? '未知原因'}（不影响上面的 Agent 工具）`}
        </div>
      )}
      {mcp.source === 'self-test' ? (
        <div style={hintStyle}>
          {'当前 elab 内核还没有 --dump-tools，已回退读 --self-test 文本表（工具清单一致，参数 schema 未展示）。'}
        </div>
      ) : null}
      <div style={{ marginTop: 'var(--elab-space-1)' }}>
        {mcp.tools.map((t) => (
          <div key={t.name} style={{ padding: '2px 0' }}>
            <span style={nameStyle}>{t.name}</span>
            <span style={{ ...hintStyle, marginLeft: 'var(--elab-space-2)' }}>{t.description}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

export function ToolsCapabilityView(props: ToolsCapabilityViewProps): ReactNode {
  const { data, loading, error, pending, notice } = props
  const [open, setOpen] = useState<Record<string, boolean>>({})
  const toggleOpen = (name: string): void => setOpen((cur) => ({ ...cur, [name]: !cur[name] }))

  if (data === null) {
    return (
      <div style={hintStyle}>
        {loading ? '正在读取工具能力…' : `工具能力读取失败：${error ?? '未知原因'}`}
      </div>
    )
  }

  const enabledSet = new Set(data.state.enabled)
  const disabledSet = new Set(data.state.disabled)
  // 目录里没有但注册面有的名字（both 模式的旧名别名）—— 也列出来，否则用户看不到自己关了什么
  const known = new Set(data.catalog.tools.map((t) => t.name))
  const extra = [...enabledSet, ...disabledSet].filter((n) => !known.has(n)).sort()
  const allOff = data.state.enabled.length === 0

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--elab-space-2)', marginBottom: 'var(--elab-space-1)' }}>
        <span style={{ fontWeight: 600 }}>{'Agent 工具（可热插拔）'}</span>
        <button
          onClick={props.onReload}
          disabled={loading}
          style={{
            padding: '2px 10px',
            fontSize: 'var(--elab-fs-xs)',
            borderRadius: 'var(--elab-radius)',
            border: '1px solid var(--elab-border-strong)',
            background: 'transparent',
            color: 'var(--elab-fg-secondary)',
            cursor: 'pointer',
          }}
        >
          {loading ? '读取中…' : '重新读取'}
        </button>
      </div>
      <div style={hintStyle}>
        {'关掉一个工具 = 从 Agent 的工具声明里摘掉它，下一步即生效，不需要重启 DSH；已发起的调用不受影响。开关状态持久化到 ~/.dsh/dsh-elab-cockpit.config.json。'}
      </div>
      <Counts data={data} />
      {notice !== null ? (
        <div style={{ ...hintStyle, color: 'var(--elab-status-ok)', marginBottom: 'var(--elab-space-1)' }}>{notice}</div>
      ) : null}
      {error !== null ? (
        <div style={{ ...hintStyle, color: 'var(--elab-status-fail)', marginBottom: 'var(--elab-space-1)' }}>{error}</div>
      ) : null}
      {allOff ? (
        <div style={{ ...hintStyle, color: 'var(--elab-status-run)', marginBottom: 'var(--elab-space-1)' }}>
          {'⚠ 当前没有任何工具启用：Agent 将完全看不到 elab_* 能力（调用会得到 UNKNOWN_TOOL）。'}
        </div>
      ) : null}

      {data.catalog.groups.map((group) => {
        const tools = data.catalog.tools.filter((t) => t.group === group.id)
        if (tools.length === 0) return null
        return (
          <div key={group.id} style={{ marginTop: 'var(--elab-space-2)' }}>
            <div style={{ fontSize: 'var(--elab-fs-sm)', fontWeight: 600 }}>{group.title}</div>
            <div style={hintStyle}>{group.intent}</div>
            {tools.map((tool) => (
              // ★ key 挂在原生元素上：client 侧的全局 JSX 声明（env.d.ts）只声明了
              //   IntrinsicElements，没有 IntrinsicAttributes —— 自定义组件带 key 会被 tsc 拦。
              <div key={tool.name}>
                <ToolRow
                  tool={tool}
                  enabled={enabledSet.has(tool.name)}
                  busy={pending === tool.name}
                  open={open[tool.name] === true}
                  onToggleOpen={() => toggleOpen(tool.name)}
                  onToggle={(next) => props.onToggle(tool.name, next)}
                  entries={group.entries.filter((e) => e.tool === tool.name)}
                />
              </div>
            ))}
          </div>
        )
      })}

      {extra.length > 0 ? (
        <div style={{ marginTop: 'var(--elab-space-2)' }}>
          <div style={{ fontSize: 'var(--elab-fs-sm)', fontWeight: 600 }}>{'旧名别名（兼容模式）'}</div>
          {extra.map((name) => (
            <div
              key={name}
              style={{ display: 'flex', gap: 'var(--elab-space-2)', alignItems: 'center', padding: '2px 0' }}
            >
              <input
                type="checkbox"
                checked={enabledSet.has(name)}
                disabled={pending === name}
                onChange={(e: any) => props.onToggle(name, Boolean(e.currentTarget.checked))}
                aria-label={`启用工具 ${name}`}
                style={{ accentColor: 'var(--elab-accent)', cursor: 'pointer' }}
              />
              <span style={nameStyle}>{name}</span>
              <span style={hintStyle}>{'已废弃的旧名别名'}</span>
            </div>
          ))}
        </div>
      ) : null}

      <McpSection mcp={data.mcp} />

      <details style={sectionStyle}>
        <summary style={{ cursor: 'pointer', fontSize: 'var(--elab-fs-sm)', color: 'var(--elab-fg-secondary)' }}>
          {`旧工具名迁移表（${Object.keys(data.catalog.legacy).length} 个）`}
        </summary>
        <div style={{ marginTop: 'var(--elab-space-1)' }}>
          {Object.entries(data.catalog.legacy).map(([old, targets]) => (
            <div key={old} style={hintStyle}>
              <span style={nameStyle}>{old}</span>
              {` → ${targets
                .map((t) => (t.action === undefined ? t.tool : `${t.tool} action=${t.action}`))
                .join('；')}`}
            </div>
          ))}
        </div>
      </details>
    </div>
  )
}
