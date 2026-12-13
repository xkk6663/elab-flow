/**
 * 串口会话"断开态"判定 —— 两侧（WebUI / DSH 面板）**同一套原因码与文案**。
 *
 * 为什么上移到共享层：这段逻辑原先在两个壳里各写一遍（`SerialWorkspace.tsx`
 * 与 `SerialPane.tsx`），改一处忘另一处就会出现"网页说设备掉线、插件说会话
 * 已关闭"的同屏矛盾。原因码是**业务词汇**，只能有一个事实源。
 *
 * 纯函数、零 I/O：快照进、原因码出。宿主差异只能是参数（这里没有差异）。
 */

export type LinkReason = 'lease-expired' | 'port-lost' | 'run-preempted' | 'closed'

export const LINK_TEXT: Record<LinkReason, string> = {
  'lease-expired': 'agent 会话租约到期，已自动释放',
  'port-lost': '设备掉线或串口丢失',
  'run-preempted': '闭环 run 需要独占串口，已让出',
  closed: '会话已关闭',
}

/** 判定所需的最小快照形状（结构化，不绑定任何宿主的具体快照类型）。 */
export interface LinkSnapshot {
  state?: unknown
  error?: unknown
  last_error?: unknown
}

/**
 * 从会话快照推原因码；`active` 为真返回 `null`（还连着，不存在断开态）。
 *
 * 快照在会话结束后**不会立刻消失**（hook 记住最后一次快照），所以这里能拿到
 * `state` / `error` / `last_error` 判据；全都没有就老实说"会话已关闭"。
 */
export function linkReasonOf(
  snap: LinkSnapshot | null | undefined,
  active: boolean,
): LinkReason | null {
  if (active) return null
  if (!snap) return null // 从没开过：不是断开，是未启动
  if (snap.state === 'reconnecting') return 'port-lost'
  if (snap.state === 'suspended') return 'run-preempted'
  if (snap.error === 'lease_expired') return 'lease-expired'
  if (snap.error || snap.last_error) return 'port-lost'
  return 'closed'
}
