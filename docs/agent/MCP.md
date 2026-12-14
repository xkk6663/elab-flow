# elab-MCP：给任意 agent 的 stdio 接入面

驾驶舱的 HTTP ICD 是**内核面**（能力全、参数多）。MCP 层把一次任务真正会用到的动作收成
**10 个意图级工具**，让 Claude Code / Cursor / Codex / 自研 harness 不必自己写 HTTP 客户端。

```
宿主 agent ──stdio(JSON-RPC)──> elab_mcp.server ──HTTP(loopback)──> cockpit.server ──> elab 内核
```

- 实现：`services/elab_mcp/server.py`（**stdlib only**，无 `mcp` SDK、无 requests）
- 入口：`python -m elab_mcp.server`（`PYTHONPATH=<repo>/services`）；Windows：`elab-mcp.cmd`
- 协议：MCP stdio（**换行分隔的 JSON-RPC 2.0**，不是 Content-Length 帧）

## 1. 十个工具（意图级，不是 HTTP 叶子 1:1）

| 工具 | 做什么 | 关键参数 |
|---|---|---|
| `elab_status` | 总览：工程与每步可用性、活动 run、串口端口/监视会话、硬件台账 | — |
| `elab_projects` | 工程清单（名字 + 根目录 + 每步可用性） | — |
| `elab_plan` | **预览**闭环计划：每步命令/产物/超时 + blockers；只读不落盘 | `project` 必填，`steps`/`clean`/`jobs` |
| `elab_run` | 发起闭环，返回 run id（不阻塞） | `project` 必填，`plan`=basic/triple/loop，或 `steps` |
| `elab_run_status` | 活动 run + 历史（默认 10 条，可按工程过滤、`history` 加到 50）；或某 run 的事件尾部（带步骤进出） | `run` 缺省=当前，`limit`/`history`/`project` |
| `elab_log` | run 日志尾部**纯文本**（可按 `step` 过滤）；没活动 run 回 `ok=false` 提示 | `run` 缺省=当前，`step`，`tail` |
| `elab_cancel` | 取消 run（杀整棵进程树）；没活动 run 回 `cancelled=false` | `run` 缺省=当前，`reason` |
| `elab_serial_session` | **开/关串口监视会话**（只读，不写串口）：`open` 按工程解析端口并登记 `actor=agent`（不授予写权）、`status` 看会话、`close` 让出口 | `action`=open/close/pause/resume/clear/status，`project`/`port`/`baud`/`lease_s`/`decoder` |
| `elab_serial_read` | 增量读串口字节（rx/tx/all），返回 `text` + `next_after` | `after`/`direction`/`limit` |
| `elab_serial_wait` | 等串口出现匹配正则（判心跳/等 OK），超时 `matched=false` | `pattern` 必填，`timeout_ms` |

**参数快照（`plan_digest`）**：`elab_plan` 会带内核算出的 `digest`（`plan_digest` + 五组字段），
`elab_run` 也会在同一份预览上回 `plan_digest` —— 两个值相等，才说明"跑的正是刚预览的那份参数"。
预览失败不影响执行（`plan_digest` 缺省），但 agent 就没有可比对的锚点了。

**无人值守的串口闭环**：`elab_serial_session action=open` →（`elab_serial_wait` 等 `\[alive\]`）
→（`elab_serial_read` 看相邻间隔 ≈1.000s、`toggles` 严格 +2）→ `elab_serial_session action=close`。
`open` 以 `actor=agent` 登记且 `allow_agent_write=false`，所以 MCP 拿不到写串口的路径；
闭环要串口时内核会等会话让出。`open` 不给 `lease_s` 时默认 **300s 租约**（每次读/wait 续租，到期内核自己收摊、面板能看到 `lease_expired`），显式 `lease_s: 0` 才是不限 —— 用完仍然记得 `close`。

**不搬进来的**：串口写、Modbus 写、`pkg install/adapt` 写盘、帧协议 save ——
这些要么需要人在环确认（`allowAgentWrite` + `confirm`），要么语义强绑定 DSH 面板；
MCP 只保留"看 → 预览 → 跑 → 等 → 读"。需要全能力时用 HTTP ICD 或 DSH 插件。

## 2. 宿主配置

### Claude Code（`.mcp.json` / `claude mcp add`）

```json
{
  "mcpServers": {
    "elab": {
      "command": "python",
      "args": ["-m", "elab_mcp.server"],
      "env": {
        "PYTHONPATH": "C:/Users/xiao1/Desktop/ELAB/dsh-elab-flow/services",
        "ELAB_COCKPIT_URL": "http://127.0.0.1:8333"
      }
    }
  }
}
```

### Windows 便捷入口

```json
{ "command": "C:/Users/xiao1/Desktop/ELAB/dsh-elab-flow/elab-mcp.cmd" }
```

### 自检（不起宿主）

```powershell
$env:PYTHONPATH="$PWD\services"
python -m elab_mcp.server --self-test     # 打印 10 个工具
python -m elab_mcp.server --dump-tools    # 同一张工具表的 JSON（name/description/inputSchema）
```

`--dump-tools` 只读、不连内核、不自启驾驶舱，输出 `TOOLS` 的 JSON 投影后退出（退出码 0）。
驾驶舱设置页「工具能力」用它展示 MCP 面能力（一次性 spawn + 60s 缓存；python 缺失或仓库根
未知时降级为 `ok=false` + 人话原因，不影响 DSH 面的展示）。
★ MCP 面**不支持逐工具热插拔**：工具表在握手时一次性取得，只能在宿主 MCP 配置里整体启停。

## 3. 自启与关闭

- 默认**自动拉起**本机驾驶舱：`python -m cockpit.server --port <URL 里的端口>`，
  轮询 `/api/capabilities` 直到就绪（上限 20s）。
- **只对本机地址自启**（`127.0.0.1` / `localhost` / `::1`）；远端地址不自启，先手动起。
- stdio 服务器退出时，**只终止自己拉起的那个进程**；别人开的驾驶舱不动。
- 不想自启：`--no-autostart`。

## 4. 跨宿主机：令牌是硬门槛

默认监听 `127.0.0.1:8333` 时**不鉴权**（本机便利）。一旦监听地址不是 loopback，
`cockpit.server` 在启动前就拒绝：没有令牌直接 `return 2`，不会"绑上再说"。

```powershell
# 服务端（被访问的那台）
$env:ELAB_COCKPIT_TOKEN="<长随机串>"
python -m cockpit.server --host 0.0.0.0 --port 8333

# 客户端（MCP 进程）
$env:ELAB_COCKPIT_URL="http://192.168.1.20:8333"
$env:ELAB_COCKPIT_TOKEN="<同一串>"
python -m elab_mcp.server
```

规则：

- 令牌只拦 `/api/*`；静态资源（前端壳）不拦 —— 否则页面打不开，连输令牌的地方都没有。
- 客户端带 `Authorization: Bearer <token>`；裸 `<token>` 也认（少一个坑）。
- 比较用 `hmac.compare_digest`（定长，避免时序侧信道）。
- **更安全的跨机做法仍是 SSH 隧道**，不暴露端口：
  `ssh -L 8333:127.0.0.1:8333 <host>`，客户端照常连 `127.0.0.1:8333`。

## 5. 错误契约（agent 怎么读）

| 情况 | 返回 |
|---|---|
| 协议层坏 JSON | JSON-RPC `error.code = -32700` |
| 未知方法 | `error.code = -32601` |
| 未知工具 / 业务失败（没工程、驾驶舱不可达、正则非法） | `result.content[0].text` 里 `{"ok": false, "error": "...", "status": ...}`，且 `isError: true` |
| `elab_plan` 有 blockers | **不是错误**：`isError: false`，blockers 在返回体 |
| `elab_log` / `elab_cancel` 遇到"没有活动 run" | **不是错误**：`isError: false`，`ok/cancelled = false` + 提示（这是"无事可做"的事实） |
| `elab_serial_wait` 超时 | **不是错误**：`matched: false` + 已收到的尾部文本 |

这条边界很重要：agent 看到 `isError` 才应该换策略；blockers / 超时是"事实"，不是"故障"。

## 6. 与 DSH 插件的关系（为什么不重复）

| 面 | 适合谁 | 边界 |
|---|---|---|
| **DSH 插件**（`packages/dsh-elab-cockpit`） | 装了 DSH 的桌面用户 | 16 个 `elab_*` 工具 + 面板可视化 + 进程托管 |
| **MCP**（本文件） | 任意支持 MCP 的 agent | 10 个意图级工具；无面板、无写门控动作 |
| **HTTP ICD** | 自研 harness / 脚本 | 全能力；自己处理 SSE 或轮询 |
| **CLI**（`elab.cmd`） | CI / 一次性命令 | 退出码即结论 |

三者共用同一个内核与同一份 HTTP 语义，不存在"某个能力只在某一层有"的实现分叉。

## 7. 测试

```powershell
$env:PYTHONPATH="$PWD\services"
python -m unittest tests.test_elab_mcp -v      # 33 例：协议形状 + 工具契约 + 错误信封 + 分层/仅 stdlib/档位门禁
python -m unittest tests.test_cockpit_token -v # 7 例：令牌鉴权（跨宿主机硬门槛）
```

冒烟（真实 stdio，一行一条）：

```powershell
'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' |
  python -m elab_mcp.server --no-autostart
```
