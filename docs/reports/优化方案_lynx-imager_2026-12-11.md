# lynx-imager 源码阅读 → elab-flow 可执行优化方案

- 日期：2026-12-11
- 阅读对象：<https://github.com/dshanpi/lynx-imager>（Tauri 2 + Rust + React，**GPL-3.0**，commit `dfb3a4b`，2026-12-10）
- 对照对象：本仓 `services/elab/**` + `cockpit/**` + `packages/dsh-elab-cockpit/**`
- 阅读方式：`git clone --depth 1` 到**仓库外的临时目录**，只读；克隆源已删除，不进入本仓
- 性质：**只取问题清单与契约，不搬任何代码**（GPL-3.0 与本仓 Apache-2.0 不兼容，见 §5）

---

## 0. 一句话结论

它是一台"产线烧录工作站"，我们是"开发闭环内核"，**产品不是一回事，但它在"硬件资源被谁占着"这件事上比我们成熟一个量级**。

更关键的是：它把这类问题**做成了统一的、可枚举、可拒绝、可解释的运行时机制**，而不是散落在各个业务模块里的 `if port_busy: raise`。
我们现在的互斥是**局部的**（串口监视 ↔ run 双向 409、debug 独占 openocd），但没有一个地方能回答：

> 现在到底哪块硬件、被谁、因为什么占着？为什么我这一步被拒了？

所以本方案只做六件事，全部围绕这条主线，**不新增任何芯片/协议能力**，不改 `flow.py`，不碰固件。

| # | 改造 | 工时 | 触碰面 |
|---|---|---:|---|
| P0-1 | **硬件租约台账**（统一互斥 + 拒绝理由聚合 + 409 带原因码） | 1 天 | 新增 1 模块 + 4 处接入 |
| P0-2 | **外部进程持有探针/串口的检测**（Keil/CubeProgrammer/串口助手） | 0.5–1 天 | 新增 1 模块 + doctor/flash/debug 前置 |
| P0-3 | **驱动三态进 `doctor` + `elab_driver`**（WinUSB 误绑识别） | 2 天 | pack 字段 + doctor + 新工具 |
| P1-4 | **串口身份五元组绑定**（防"插错板"） | 1 天 | `projects/*.yaml` + 连接前比对 |
| P1-5 | **破坏性动作参数快照**（改一个参数，旧确认自动失效） | 1 天 | `elab_run` confirm + plan digest |
| P2-6 | **串口断开 = 只读历史态 + 原因码** | 0.5 天 | 纯前端（两套薄壳） |

---

## 1. 我读了哪些文件，各自给出了什么可执行信息

| 文件 | 大小 | 给出的可执行信息 |
|---|---:|---|
| `src-tauri/src/hardware_safety.rs` | 10 KB | **全局 + 按资源作用域**的独占台账：`try_begin(owner, op, scope)` / `try_begin_scoped(..., resource_key)`；RAII guard 自动释放；冲突返回 `HARDWARE_TASK_ACTIVE:…`；`active_reasons()` 跨子系统聚合"为什么现在不能动硬件" |
| `src-tauri/src/flash_owner.rs` | 11 KB | **外部进程持有检测**：枚举进程，只认 `parent != self`（不把自己的子进程当外部），命中报 `FLASHER_IN_USE:另一个进程正在运行 X（PID n）`；读旧版台账用只读连接 + 150 ms busy_timeout，**库不存在绝不创建** |
| `src-tauri/src/imager_drivers.rs` | 23 KB | 驱动安装四件事：① 按厂商的 VID:PID 表（**只登记下载模式 ID**）；② 只从 zip 里抽 7 个签名 `.inf/.sys/.cat` 并逐个 sha256；③ 安装期间**持有文件句柄**（`share_mode(1)`）防替换；④ 安装脚本**退出码 → 中文结论**映射表 |
| `src-tauri/src/imager_pnp_driver.ps1` | 1 KB | **判定驱动是否真的绑上**：`Get-CimInstance Win32_PnPEntity -Filter "Present = TRUE"` → `PNPDeviceID -like 'USB\VID_1F3A&PID_EFE8\*'` → `Service -ne 'usbUDisc'` 或 `ConfigManagerErrorCode -ne 0` 即不合格；UAC 取消（1223）单独识别 |
| `src-tauri/src/station/serial_binding.rs` | 7 KB | **串口身份五元组** `(port, vid, pid, serial_number, interface_number)`；三态 `online / offline / unknown`；同一串口不得绑两块板；物理口变了报"烧录口已变化" |
| `src-tauri/src/station/mcp.rs` | 24 KB | agent 接口形态：启动时 `rand 32B` 生成 token、`Bearer` 校验、局域网 listener **只放行私有网段**（不放行 127.0.0.1）、默认关 |
| `src-tauri/src/station/mod.rs` | 34 KB | 每个端口两个独立开关：`agent_flash` / `agent_bind`（"能不能替你烧"与"能不能替你换配置"分开授权，新口默认只给前者） |
| `src-tauri/src/content_digest.rs` | 2.6 KB | 摘要用 **长度前缀分帧** 再 HMAC（`[ab][c]` 与 `[a][bc]` 不同摘要）；密钥存系统凭据库 |
| `docs/design/05-状态异常与安全规则.md` | 2.8 KB | **状态阶梯**：写入完成 / 校验通过 / 重启完成 / 启动待确认 四段互不替代；**破坏性动作保护**：擦写重启必须属于同一参数快照，目标/镜像指纹/路线/结束动作任一变化 → 旧确认失效 |

它自己的测试手法也值得抄（`#[ignore]` 的"只 stage 不安装"、断言写句柄被拒、用改名进程当"外部占用者"做集成测试）——见 §4 验收列。

---

## 2. 六项改造（可执行）

### P0-1 硬件租约台账 `services/elab/hardware_lease.py`（新）

**它怎么做**

- 一个进程级 `activities: {id → (owner, operation, scope, resource_key)}`，`try_begin` 冲突即抛，RAII 释放；
- `resource_key = None` 表示全局操作（与所有冲突），有 key 的操作**只有 key 相同才冲突**（所以两台板、两个口可以并行）；
- `active_reasons()` 把"串口在监视 / 有 run 在跑 / debug 会话开着 / 批量任务在跑"合成一个**人可读列表**，用于拒绝时告诉用户"等什么"。

**我们的现状**

| 位置 | 现状 |
|---|---|
| `cockpit/server.py` | 串口监视与闭环 run **双向 409**（已是很对的语义） |
| `services/elab/monitor.py:228,291,372` | 打不开/选不到口 → 失败并给原因（**只覆盖 monitor 自己**） |
| `services/elab/flash.py:408-417` | openocd gdb 端口 3333 被占 → 给提示（**端口级临时检查**） |
| `services/elab/debugsession.py:300-307` | 端口三次被占 → 报 `debug-port-hijacked` |
| `serialmon` / `serialwidgets` / `modbusmaster` | 各自开自己的口，**互不知情** |

结论：**互斥存在，但没有统一台账**；错误码风格已统一（`debug-port-hijacked` 这种），可以直接复用这套口味。

**改成什么**

```python
# services/elab/hardware_lease.py（纯标准库）
class LeaseError(Exception):          # code="hardware-busy"
    code, reasons, key

def acquire(owner, operation, *, scope="", key=None, ttl_s=None) -> Lease  # 上下文管理器
def snapshot() -> dict                # {"busy": bool, "activities":[{owner,op,scope,key,since,ttl}]}
def reasons() -> list[str]            # ["串口监视占用 COM10（agent, 12s）", ...]
```

- `key` 规范（**必须是物理资源标识，不是名字**）：
  - 串口：`serial:<com>:<vid>:<pid>:<serial_no>`（后三项来自 P1-4 的身份解析；拿不到时退化为 `serial:<com>`）
  - 探针：`probe:<backend>:<interface_cfg>`
  - 全局：`None`（如"环境自检 / 装驱动 / 批量"）
- **接入点（4 处）**：
  1. `monitor.py` / `serialmon` 开监视 → `acquire(owner="agent"|"human", op="串口监视", key=serial_key)`；
  2. `run.py` 的 flash / debug_verify / monitor 步骤 → 各自拿 key；
  3. `debugsession.py` open → `acquire(op="调试会话", key=probe_key)`；
  4. `modbusmaster` 打开 → 复用已有串口会话的 key（它本来就"挂在已开的会话上"，不该再要一把锁）。
- **接口**：`GET /api/hardware` → `snapshot()`；所有 409 响应体统一 `{ok:false, code:"hardware-busy", reasons:[...], key}`（现在只有一句文字）。
- **工具**：`elab_status` 增 `hardware` 段；`elab_guide` 增一条"为什么被拒 → 该等谁"。

**验收**

- 单测 6 例：同 key 冲突 / 不同 key 并发 / 全局互斥 / 异常退出仍释放（`with` + 抛异常）/ `snapshot` 形状 / TTL 到期自动释放；
- 集成：监视中 `POST /api/run` → 409 且 `reasons` 含"串口监视占用 COMx"；关掉监视再跑 → 202；
- **口径一致**：CLI / 驾驶舱 / 面板三条路径打印同一份 `reasons`（现在三处文案各写各的）。

**风险**：低。唯一要小心的是 `modbus` 与串口会话共锁——别给 modbus 单独 key，否则会和自己的串口会话互斥。

---

### P0-2 外部进程持有检测 `services/elab/devown.py`（新）

**它怎么做**

- 枚举进程 → 找名字匹配的"外部持有者"（`openixcli / openrockcli / uuu / dfu-util`）；
- **只认 `parent != self`**：否则会把自己刚 spawn 的 openocd 当成"别人在跑"；
- 命中 → `FLASHER_IN_USE:另一个进程正在运行 openixcli（PID 1234）。请等待它结束后重新检测`；
- 读外部台账时用只读连接 + 超时，**库不存在就返回"状态未知"，绝不创建**（有单测断言 `!path.exists()`）；
- 拿不到状态 → `FLASH_OWNER_UNKNOWN`，**不假装空闲**。

**我们的现状**

- `_winproc.py` 只做 Job Object（杀孤儿），**没有进程枚举**；
- `serialport.py:470-479` 有一张 `_LOST_ERRORS` 表（5/6/22/31/995/1117/1167/1617），说明我们**已经能识别"口被别人抢走/设备拔掉"**，但只能事后报"打不开"，**说不出是谁**；
- 典型事故：Keil / STM32CubeProgrammer / J-Link 占着 ST-Link，openocd 报 `Error: open failed` 或 `unable to find a matching CMSIS-DAP device`，用户看到的是天书。

**改成什么**

```python
# services/elab/devown.py
def scan(names: list[str]) -> list[Holder]      # Holder(pid, name, parent)
def check_start(kind: str) -> None              # 抛 LeaseError(code="device-busy", ...)
```

- 名单**不进内核**：放 `elab.host.yaml: external_holders: [openocd, STM32CubeProgrammer, JLink*, pyocd, st-flash, putty, ...]`（这是主机事实，和 `probes.list` 同类）；
- 探针/串口前置检查：`flash`、`debug open`、`monitor` 开之前各跑一次；
- Windows 用 `tasklist /FO CSV` 或 `Get-CimInstance Win32_Process`（**不引第三方库**）；Linux 读 `/proc/*/stat`（注意 `comm` 带括号且可能含空格——它踩过这个坑，注释里写了）。

**验收**

- 集成测试：`copy ping.exe → 改成 openocd.exe → 起 9 秒`（它用的就是这招），断言报错含 PID；`taskkill` 后 `check_start` 通过；
- 断言**自己的子进程不误报**：先 `spawn` 一个同名进程并记 parent，再检测 → 必须放行；
- 断言无权限/读不到 → 返回 unknown 而不是"空闲"。

**风险**：低。名单是主机配置，误报代价是"多问一句"，漏报代价是"看不懂的 openocd 报错"。

---

### P0-3 驱动三态进 `doctor` + `elab_driver`（把上一份的 A1 收敛成可实现形态）

**它怎么做（可直接照的判据）**

```
设备存在     : Get-CimInstance Win32_PnPEntity -Filter "Present = TRUE"
              PNPDeviceID -like 'USB\VID_<vid>&PID_<pid>\*'
绑对了       : Service -eq <期望服务名> 且 ConfigManagerErrorCode -eq 0
未安装       : Service 为空 / ConfigManagerErrorCode = 28
被换过驱动   : Service -eq 'WinUSB'（Zadig 装的）而期望不是它
装完要重启   : pnputil 退出码 3010
用户取消 UAC : 退出码 1223
```

**关键结论**：**判据是 `Service` 名 + `ConfigManagerErrorCode`，不是"设备在不在"**。这正是我们缺的那一层。

**我们的现状（可复用的地基比想象中多）**

- `serialport.py:483 _instance_id_for_com()` 已经在遍历 `HKLM\SYSTEM\CurrentControlSet\Enum\USB`，能拼出 `USB\VID_xxx&PID_xxx\<inst>`；
- `serialport.py:537 restart_device()` 已经在用 `pnputil /restart-device`，并且**拿不到管理员就老实说"请拔插"**（这条价值观和我们一致）；
- `doctor.py`（30 KB）只有工具链/探针/串口三类检查，**没有驱动绑定检查**；
- `envpacks/manifest.json` 的 `sha256` 全为空（见上一份报告的 A2）。

**改成什么**

1. **pack 声明（芯片知识留在数据层）**：
   ```yaml
   drivers:
     - match: { vid: "1f3a", pid: "efe8", mode: download }   # 只登记下载模式
       want_service: usbUDisc
       label: 全志 FEL 驱动
       install: { kind: pnputil, inf: drivers/usbdrv.inf, files: [...签名白名单...], sha256: "…" }
       offline: { accept: folder | zip }
   ```
2. **`doctor.py` 增 `drivers` 段**：三态 `ok / wrong-binding / missing` + 一句可执行建议（"设备在但绑到 WinUSB：用离线包重装，或换一个 USB 口"）；
3. **`elab_driver`**：`action=probe|install|offline`
   - `install` 必须过 **`allowAgentWrite`**（与 flash 同级）**且**先拿 P0-1 的**全局租约**（装驱动是独占硬件操作——它就是这么做的，`try_begin("LYNX Imager","安装 USB 驱动")`）；
   - 只抽签名白名单文件、逐个 sha256、**安装期间持有句柄**；
   - 退出码映射表照它的形状（3010=需重启、1223=用户取消、0=已加入驱动库待插板…），但**文案重写**；
4. **安装后复检**：装完立刻重跑 `probe`，只有真的 `Service == want_service` 才报 ok（它这一点做得很硬：`exit 8` = "驱动库里有了，但没确认绑定"）。

**验收**

- 用离线 fixture 的 PnP 输出（三份 JSON：正常 / WinUSB / 空 Service）→ 断言三种结论与建议文案；
- `--dry-run` 断言 install 的 argv **逐字等于** `pnputil /add-driver <inf> /install`；
- 断言未开 `allowAgentWrite` 时 `install` 返回 `write-gated` 且**不产生任何发盘动作**。

**风险**：中。pnputil 要管理员权限——**绝不静默提权**，只提示 + 人确认（它用 `Start-Process -Verb RunAs`，那是桌面壳的特权；我们是内核，只能把原因说清楚）。

---

### P1-4 串口身份五元组绑定（防"插错板"）

**它怎么做**

- 保存的是 **`(port, vid, pid, serial_number, interface_number)`**，不是 `COM10`；
- 每次连接前比对 → `online / offline / unknown` 三态；
- 同一串口**不得绑两块板**；物理口变了直接报"烧录口已变化，请重新选择"。

**我们的现状**

- `projects/*.yaml` 只写 `serial: { port: COM10 }` —— **换一块板插同一个口，名字一模一样，没人发现**；
- `Port` 数据类（`serialport.py` 顶部）只有 `name / device / kind / desc`，**没有 vid/pid/sn**；
- `list_ports()`（`serialport.py:184`）走 pyserial，而 pyserial 的 `ListPortInfo` **本来就有 vid/pid/serial_number**——白拿了。

**改成什么**

1. `Port` 扩四个可选字段（`vid, pid, serial_number, interface_number`），pyserial 路径直接取；ctypes 路径从 `_instance_id_for_com` 的实例 ID 里解析；
2. `projects/*.yaml` 的 serial 增可选 `expect: {vid, pid, sn}`；缺省 = 不校验（向后兼容，旧工程照跑）；
3. 连接前比对 → `ok / mismatch / unknown`；`mismatch` **直接拒跑**并给："这块板不是这个工程的（VID/PID/SN 不符）"；
4. `elab adapt` 首次接入时自动填 `expect`（"学习一次，之后防错"）。

**验收**

- 单测：五元组全等 → ok；SN 不同 → mismatch；设备枚举不可用 → unknown（**不冒充 ok**）；
- 集成：把 `expect.sn` 改成别的值 → `elab loop` 在 flash 前失败并给正确文案，且**不产生烧录动作**。

**风险**：低。注意国产 CH340 常**没有序列号**（SN 为空）——此时只能退化为 vid/pid 校验，并在面板标注"此适配器无唯一序列号"。

---

### P1-5 破坏性动作参数快照（确认绑定到 digest）

**它怎么做（规则原文级）**

- 擦除、写入、重启必须属于**同一个本次任务参数快照**；
- 目标设备、镜像指纹、路线、存储、结束动作**任一改变 → 旧确认失效**；
- **写入或校验失败时不得执行预定重启**；
- 不提供"永久允许所有擦写"；
- AI 请求与手动任务**使用同一确认模型**。

**我们的现状**

- `allowAgentWrite` 是**会话级开关**（开一次，之后所有写动作都放行）——这正好是它明确拒绝的"永久允许所有擦写"；
- `rev` 乐观锁保护的是**配置文件**（`projects/*.yaml` 的改），不是"本次烧录的确认"；
- `elab_run` 有 `confirm`，但**确认绑的是"这次调用"，不是"这组参数"**：确认之后改 yaml 再跑，旧确认照样生效。

**改成什么**

1. `plan` 已经能 materialize argv（`elab run --dry-run` 打印的就是执行器实际用的）→ 顺手算 `plan_digest = sha256(规范化 argv + 端口身份 + 镜像/产物指纹 + 结束动作)`；
2. 确认记录存 `{digest, at, actor}`；执行前重算 → 不等则 `409 confirm-stale`，要求重新确认（**不静默沿用**）；
3. `allowAgentWrite` 从"开关"升级为"**开关 + 单次确认**"：开关决定 agent **能不能请求**，单次确认决定**这一次能不能执行**（两者都过才行）；
4. 失败短路：`flash` 或 `debug_verify` 失败 → `monitor`/重启步骤**直接跳过并标注 `skipped(upstream-failed)`**，不发任何复位命令。

**验收**

- 改 `projects/x.yaml` 的 `chip` 或 `serial.port` → 旧 confirm 被拒 `confirm-stale`；
- 同参数重复确认**幂等**（不重复执行，返回已有 runId）；
- 失败短路：模拟 flash 失败 → 断言**没有** `monitor reset run` 子进程被 spawn（用假 openocd 记录 argv）。

**风险**：中。第 3 条动到**仓库红线**（`allowAgentWrite + rev`），必须先写进 `docs/design/` 再改代码；`AGENTS.md` 也要同步一句。

---

### P2-6 串口断开 = 只读历史态 + 原因码

**它怎么做**：断开后保留历史、隐藏输入光标、雾化画布、标题栏「已断开·只读历史」徽章、末尾一条低干扰时间戳分隔线。

**我们的增量（它没有的）**：**原因码**。我们有 409 与租约，能把"为什么断"说准：

| 原因码 | 触发 | 面板文案 |
|---|---|---|
| `lease-expired` | agent 租约到期自动释放 | 已断开：agent 会话租约到期 |
| `run-preempted` | 闭环 run 需要独占该口 | 已断开：闭环 run 正在使用该串口 |
| `port-lost` | 设备拔出（`_LOST_ERRORS` 命中） | 已断开：设备已拔出（ERROR_IO_DEVICE） |
| `external-owner` | P0-2 检出外部进程 | 已断开：另一个程序抢占了该串口 |

**落地**：`SerialPane.tsx` + `SerialWorkspace.tsx` **两套薄壳共用**一个 `DisconnectedState` 组件（放共享层，别各写一份）；事件带 `reason` 字段（内核侧在关闭会话时补上）。

---

## 3. 顺序与批次

| 批次 | 内容 | 为什么这个顺序 | 预估 |
|---|---|---|---|
| 1 | P0-1 租约台账 | 后面四项**都要用它的 key 与拒绝理由**，先立骨架 | 1 天 |
| 2 | P0-2 外部进程检测 | 只依赖 P0-1 的 `key`，独立可验收 | 0.5–1 天 |
| 3 | P1-4 串口身份 | 给 P0-1 的 `serial_key` 补上 vid/pid/sn（否则 key 只是 `COM10`） | 1 天 |
| 4 | P0-3 驱动三态 | 用到 P0-1 的全局租约 + `_instance_id_for_com` 的地基 | 2 天 |
| 5 | P1-5 参数快照 | 要改红线，先出设计文档再动代码 | 1 天 + 评审 |
| 6 | P2-6 只读历史态 | 纯前端，任何时候可插队 | 0.5 天 |

第 1–3 批**不触碰固件、不改 `flow.py`、不改 `capabilities.meta` 版本约定**。

---

## 4. 明确不借

| 项 | 原因 |
|---|---|
| 批量产线 / 插入即烧 / 16 工位槽位 | 那是**产线**产品形态；我们是开发闭环，做了就是两个产品揉在一起 |
| 学习中心 / 课程包 / 教材 / 评测 | 完全另一条产品线 |
| 云端账号、同步、鉴权服务器（`auth/`、`cloud_sync.rs`） | 我们有"零服务器市场索引"，引入账号体系会毁掉这个优点 |
| CH347 电源控制、SSH 隧道、Rockusb/SPL 打包 | 硬件与目标不同，与我们"芯片无关内核"的定位无关 |
| 12 文件白名单、Tauri 命令注册、`invoke_handler` 清单 | 那是它的壳结构，抄了只会把我们的边界搞乱 |
| **整段复制任何 Rust 代码** | GPL-3.0，见 §5 |

**值得单独拎出来说的一个"半借"**：它每个端口两个独立开关（`agent_flash` / `agent_bind`——"能不能替你烧"与"能不能替你换配置"分开授权）。
我们的 `allowAgentWrite` 是**一个全局开关**。要不要拆成两级，属于**产品决策**（会和 P1-5 一起动红线），本方案只提出问题、不给结论。

---

## 5. 法务与边界

- `lynx-imager` 是 **GPL-3.0**。它是强传染许可：**任何一行代码进入本仓，本仓（Apache-2.0）就必须整体按 GPL 分发**。所以本方案的所有落点都是**用我们自己的语言与结构重写**（Python 内核 / TS 面板），只借"问题清单、判据、契约、验收手法"。
- 本方案没有建议引入它的任何文件、配置或依赖；`src-tauri/**` 一行未拷。
- 上一份报告里的 `dsh-lynx`（UNLICENSED）依然**不解包、不反编译**——那份报告与本方案的全部输入都是公开资料 + 这份 GPL 源码。
- 若将来真要从它搬代码，唯一合法路径是**把整个本仓切到 GPL**，这需要你明确决策，不存在"只搬一个小文件"的选项。

---

## 6. 一句话落地建议

**先做 P0-1。** 它不改变任何现有行为（409 语义不变，只是从"一句话"变成"一份带原因码的台账"），却能让后面四项都有地方挂。
做完之后你会发现 `doctor` 的输出突然变得能回答"为什么我不行"——那正是它比我们多出来的那一层。

---

## 7. 落地记录（2026-12-11 当日实现）

| 项 | 状态 | 落点 | 验证 |
|---|---|---|---|
| P0-1 硬件租约台账 | ✅ 已落地 | `services/elab/hardware_lease.py`（新）；`GET /api/hardware`；`/api/hardware` 附 `external` 段 | `tests/test_hardware_lease.py` 15 例 |
| P0-2 外部进程检测 | ✅ 已落地 | `services/elab/devown.py`（新）；`doctor` 的 `devown.*` 段；烧录/调试**失败时**追加原因 | `tests/test_devown.py` 12 例（含改名进程真实进程表用例）+ 手工正例验证 |
| P1-4 串口身份 | ✅ 已落地 | `serialport.Port` 加 `vid/pid/serial_number/hwid`；`usb_identity()` / `identity_status()`；`doctor` 的 `proj.<name>.serial_identity` 段 | `tests/test_serial_identity.py` 13 例 |
| P0-3 驱动三态 | ✅ 已落地 | `services/elab/drivers.py`（新）；`doctor` 的 `drivers.*` 段；`elab driver [probe\|install\|offline]` | `tests/test_drivers.py` 16 例 |
| P1-5 参数快照 | 📄 设计已出（未改代码） | `docs/design/技术方案_破坏性动作参数快照.md` | 需评审通过；S1「只算摘要不拦」可先做 |
| P2-6 只读历史态 | ✅ 已落地 | `SerialWorkspace.tsx` + `SerialPane.tsx`：断开原因码 + 「已断开 · 只读历史」徽章 + 底栏边界说明 + 输入占位 | 两侧 `tsc --noEmit` / 构建通过（见下） |

全量内核单测：**920 例通过（4 skip）**；`elab doctor` 实跑通过，新增 `devown.free` 与 `drivers.none` 两行已出现在报告里。

前端两侧：`cockpit/web` 的 `npm run build`（`tsc --noEmit` + vite）通过；
插件包 `npm run build`（host tsc + client bundle + 契约校验）通过，`lib/client.js` 已随之重建。
插件 `npm test` 有 **2 例失败，均与本次改动无关**（已用 `git show HEAD` 核对）：

- `默认内核版本可被环境包清单/UI 共用`：内核 `__version__ = 4.1.0`，插件 `envpack.ts:100` 仍是 `'4.0.0'`（版本漂移，待同步）
- `§4.4-3 适配器隔离`：`SerialPane.tsx` 在 HEAD 版本里就已 `import '../kernel-http/icd-client.ts'`（历史遗留，非本次引入）

### 实现时对方案的三处**主动收窄**（都与仓库既有约束有关，值得记下来）

1. **串口仍由 `_serial_yield_*` 说了算，台账只记账。**
   原方案写的是"统一互斥"，但串口让位/回归已有引用计数与 `preexisting` 语义；
   再叠一层锁会出现"两个互斥互相打架"。所以 `hardware_lease` 在串口这条线是**只读投影**，
   真正补上互斥的是**探针 key**（原来 flash 与 debug 各自抢 openocd，没有统一台账）。
2. **驱动安装不做静默提权，也不自动装。**
   它是桌面壳，能用 `Start-Process -Verb RunAs` 弹 UAC；我们是内核 + agent 面，
   所以 `elab driver install` 要求 `--yes` **且**已是管理员，否则只给指令。
   `offline` 这一档只输出"该在哪个目录跑哪条命令"，不做解压替换（避免与签名校验口径打架）。
3. **外部进程只在失败时提示，不做前置拦截。**
   原方案写"flash/debug 前置检查"。实现时改成**失败后归因**：
   "Keil 开着"不等于"这次不能烧"，预拦会误伤；而失败时告诉用户"是 openocd.exe（PID 36472）占着"，
   正好补上 `Error: open failed` 的信息缺口。`doctor` 仍会提前告知（`warn`，不 `fail`）。

### 没改 `packs/official/**` 的原因

`drivers:` 字段**已支持但未启用**：往官方包里加字段会改变包内容哈希，`market/index.json`
与 `elab pkg index --check` 会立刻漂移。要启用时按顺序做：写进包 → `elab pkg index` → 提交索引。

---

## 收尾（2026-12-12）：S1 参数快照 + 两处结构收敛

上一轮遗留的"2 例插件测试失败"与 P1-5 的 S1 阶段，本轮一次做完。

### 1. 两例既有失败的处置

| 失败项 | 处置 | 说明 |
|---|---|---|
| `默认内核版本可被环境包清单/UI 共用` | **改测试语义，不改常量** | `DEFAULT_KERNEL_VERSION='4.0.0'` 是**刻意滞后**（CHANGELOG V4.1.0 段与 `.workbuddy/memory/2026-11-26.md` 都写明"待 Release 上线再同步"；实测远端 `git ls-remote --tags origin` 只有 `v4.0.0`，`v4.1.0` 仅本地）。改成断言**方向**（插件默认 ≤ 仓库内核）+ 落后时 CHANGELOG 必须写明"待发布" |
| `§4.4-3 适配器隔离` | 端口注入 | `app/ports.ts` 的 `SerialPort` 新增 `serialXfer(...)`；`SerialPane.tsx` 删掉 `../kernel-http/icd-client.ts` 直连，改 `api.serialXfer` |

★ 第一项值得单独记：原测试断言"插件默认版本 == 内核版本"，而真实发布节奏是"内核先 bump、插件等归档上线后跟"。
这条断言因此**每发一版必红一次**，且红了之后最省事的修法（把常量改成新版本）恰好是**错的** —— 会让 auto-provision 去拉不存在的归档。

### 2. S1：`plan_digest`（只算不拦）

新模块 `services/elab/plandigest.py`：把"会动物理世界"的参数压成短哈希。

- 参与哈希的五组：目标（工程/芯片/器件/包）、链路（探针+interface/串口+USB 身份/波特率）、动作（步骤串，顺序敏感）、落盘（镜像名/格式/地址/字节数/sha256）、收尾（烧后动作）。
- 刻意排除：工作目录绝对路径、时间戳、run_id、日志级别（变化频繁且与硬件参数无关，混进去会让哈希永远对不上）。
- 出口只有一处：`run.preview()` 注入 `digest` → `elab run --dry-run`、`/api/plan`、两套壳的预览面板**同时**拿到；面板只显示不复算。
- `diff(a, b)` 已预留给 S2 的 `stale_fields`（本轮不拦截）。
- 测试：`tests/test_plandigest.py` 7 例（稳定/顺序敏感/端口变化/镜像内容变化/镜像缺失不抛/空白填充不改哈希/无端口不报错）。

实跑样例：`elab run -p STM32F103C8T6 --dry-run --steps build,flash` →
`参数快照 sha256:90d3c1403878608d（确认 = 这一份参数）`。

### 3. 断开态逻辑上移共享层（顺手修掉"重复即漂移"）

P2-6 落地时 `LinkReason` / `LINK_TEXT` / `linkReasonOf` 在两个壳各写了一份（靠注释"逐条对齐"）。
本轮上移 `packages/cockpit-ui-core/src/serial-link.ts`，两侧只 `import`；新增 5 条判据表测试（含优先级：`state` 先于 `error`）。

### 4. 验证

内核 **927 例通过（4 skip，31 s）**；插件 `npm test` **171/171 通过**、`npm run build` 与 `verify:contract` 通过；
共享层 45/45；`cockpit/web` 构建通过（93 modules）；`elab doctor`、`elab pkg index --check` 均通过。

分层与架构的完整审查结论见 `docs/reports/架构审查_分层解耦_2026-12-12.md`。
