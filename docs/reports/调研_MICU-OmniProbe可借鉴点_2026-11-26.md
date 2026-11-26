# MICU-OmniProbe 源码调研：可借鉴点与移植判定

- 调研日期：2026-11-26
- 对象：<https://github.com/zuoliangyu/MICU-OmniProbe>（Rust + Tauri + React，README 宣称 MIT，**仓库无 LICENSE 文件**，v3.3.0）
- 对照对象：本仓 `services/elab/**` + `cockpit/**` + `packs/**` + `providers/**`
- 结论性质：只做源码阅读与能力判定，**未改动任何代码**

---

## 0. 一句话结论

它是「一人工作室做出来的桌面版五合一调试器」，我们的是「YAML 驱动的上板闭环编排 + 驾驶舱」。
**技术栈基本不可复用（Rust/Tauri vs Python 标准库 + Web 驾驶舱），但有两个真缺口值得马上补**：

1. **CMSIS-Pack（.pack / PDSC / FLM）导入 → 芯片描述自动生成** —— 我们接新芯片仍要手写 `chips/*.yaml` + 猜 `openocd_target`，他们把这条链全自动化了（`pack/target_gen.rs` 960 行 + `pack/flash_algo.rs` 650 行）。这是**唯一能直接降低我们市场扩张成本**的模块。
2. **Windows 串口 OS 驱动队列扩容 `SetupComm(64K/8K)`** —— 他们实测把默认 4 KB 提到 64 KB，921600 baud 下可扛 ~700 ms 调度抖动；我们 `serialport.py` 已有 ctypes 层，加 20 行即可对齐。

除此之外，**他们 60% 的"卖点功能"我们已经有了，而且做得更严**（触发捕获、会话录制、包安装安全、帧协议自动学习）；剩下的是**定位不同**（RTT / BLE / CAN / 源码级调试面板），要不要跟是产品决策，不是技术借鉴。

**许可证红线**：README 只有一枚 MIT 徽章，仓库根目录没有 `LICENSE`，GitHub API `license` 字段为 `null`。严格讲当前不构成有效 MIT 授权（MIT 要求随附许可文本）。**结论：不复制任何源码片段**，只借鉴公开的设计思路、常量与算法（思想不受版权保护）；确需移植某段代码时，先请作者补 `LICENSE`。

---

## 1. 对象事实卡

| 项 | 值 |
|---|---|
| 语言 / 规模 | Rust 后端 36 文件 / **12,205 行**；TS/TSX 前端 188 文件 / **39,081 行**；集成检查脚本 30 个 / 4,601 行（`scripts/check-*.mjs`） |
| 许可 | **无 LICENSE 文件**；README 徽章写 MIT；GitHub 元数据 license=null |
| 活跃度 | 2026-01-21 建仓，2026-11-24 最后推送；**81 个版本条目**（CHANGELOG 123 KB），111 stars |
| 形态 | Tauri 2 桌面应用；左侧 7 个工作台（烧录 / RTT / 串口 / 日志 / 控制面板 / 蓝牙 / 调试）+ 右侧配置检查器 + 底部日志 |
| 探针路线 | **probe-rs 0.32 库直驱**（CMSIS-DAP DAPv1 HID / DAPv2 WinUSB、J-Link 官方 DLL、ST-Link 理论可用），**不依赖 openocd / gdb 进程** |
| 芯片知识 | 运行时从 Keil CMSIS-Pack 扫描生成 probe-rs target YAML，落在应用数据目录（**不可分发、不可版本化**） |
| 测试 | 检查脚本各跑独立进程，一个失败不影响其余（`scripts/run-checks.mjs`），无测试框架 |
| 配套 | `RTTBSP/`（SEGGER RTT 4 个源文件，可离线导出）+ `examples/gd32-rtt/`（整个 STM32F4 HAL 工程）+ `skills/micu-omniprobe-ai/`（AI 桥接 Skill） |

---

## 2. 最值得读的 8 个文件

| 文件 | 职责 | 为什么值得读 |
|---|---|---|
| `src-tauri/src/pack/target_gen.rs`（43.8 KB） | PDSC → probe-rs target YAML；family/subFamily/device **三级继承**；算法按「名字+Flash 容量」去重 | 我们要做的 PDSC→`chips.yaml` **就是它的 Python 版**，继承逻辑直接照抄语义 |
| `src-tauri/src/pack/flash_algo.rs`（25 KB） | 从 `.FLM`（ELF）抽 Init/UnInit/ProgramPage/EraseSector/EraseChip 符号 + 重定位 blob + 解 `FlashDevice` 结构 | CMSIS Flash 算法的**事实标准实现**，含结构体逐字段偏移 |
| `src-tauri/src/serial/local.rs` | 串口打开/读写、DTR/RTS、**`SetupComm(65536, 8192)`** | 高波特率丢字节的根治手段，20 行 Win32 调用 |
| `src-tauri/src/ai_bridge.rs`（32 KB） | 本机 TCP NDJSON 桥：遥测批 + 文本行 + 写命令 | 本地端口被浏览器"跨协议打洞"的防御写法；来源级写授权 |
| `src/lib/triggerCapture.ts` | 条件触发 → 冻结前后窗口 | 「滚动缓冲本身就是预触发缓冲」这个洞察把实现从基建缩成状态机 |
| `src/lib/sessionRecord.ts` | `ek.session/v1` 原始字节会话录制 + 流式回放 | schema 版本化 + 分块 base64，可离线重放改解析器 |
| `src/lib/dataFraming.ts` | 文本分帧：增量扫描游标 + 残帧 1 MB 上限 | 190 ms → 48 ms 的同款优化（CHANGELOG:433） |
| `src-tauri/src/serial/file_transfer.rs` | XMODEM / XMODEM-1K / YMODEM / ZMODEM（`zmodem2` crate） | 我们完全没有的文件传输层；`is_exclusive()` 与 AI 写入互斥 |

---

## 3. 能力对照表（只看重合面）

| 能力 | MICU-OmniProbe | 本仓现状（源码锚点） | 判定 |
|---|---|---|---|
| 烧录 | probe-rs 直驱，FLM 算法在 RAM 里跑 | openocd 命令行 + `chip.debug.openocd_target` 手写（`flash.py:31-60`） | 路线不同，**不移植** |
| 接新芯片 | 导入 `.pack` → 自动扫出全部 device + 算法 + SVD | 手写 `packs/official/st/stm32/chips/*.yaml`，含 3 个人肉坑位注释 | **我们缺，高价值** |
| 芯片知识存放 | 运行时缓存（应用目录，不可分发） | `packs/**` + `market/index.json` + 内容哈希 + 版本 | **我们强** |
| 源码级调试 | probe-rs + `addr2line` + `gimli`，会话独立于烧录/RTT | gdb MI + openocd 长驻会话（`debugsession.py` / `gdbmi.py` / `svd.py`） | 我们已有，面板形态可参考 |
| RTT | 核心卖点：多通道上下行、控制块三法定位、boot/app 双控制块自动切换 | 明确不做（`rtos.py:3` 注释） | **缺口，战略项** |
| 串口接收 | 本地/TCP/UDP/模拟数据 + 分帧 + 解析调度 | pyserial / ctypes 三层降级（`serialport.py`） | 我们路线更稳 |
| 高波特率可靠性 | `SetupComm` 扩 OS 队列 64 KB | 无（`SetCommState` 有，队列未调） | **我们缺，低成本** |
| 帧协议 | 可视化设计器 + 协议库 + 通用二进制 | `serialframes.py` + `serialcodec.py` + **`framelearn.py` 自动学习/可逆验证/打分/codegen** | **我们强（agent 友好），他们 GUI 友好** |
| 触发捕获 | 4 态状态机 + 前置窗口复用滚动缓冲 | `serialmon.py` 预录环形缓冲 + 字段级/frame_index 条件 + 不截半条 JSON | **我们已有且更细** |
| 会话录制 | `ek.session/v1` 原始字节，可回放重算 | `serialmon.py` JSONL 录制（含 truncated / 写盘失败处理） | 我们已有，格式不同 |
| 波形抽稀 | 像素桶 min/max 包络（CHANGELOG:417） | 同样按像素桶保 min+max（`SerialWorkspace.tsx:2338`） | **已对齐** |
| 滤波 / FFT | 参数化 SOS 设计 + MATLAB 导入 + 频响预览 | 无（零 numpy 依赖） | 缺，看场景 |
| CAN / DBC | SLCAN + 经典 CAN + CAN FD + DBC 信号 + 节点映射 | 计划里明确"不做 DBC/CAN FD"（`执行计划_拓展协议学习计划`） | 定位决定，不跟 |
| 离线日志分析 | 流式导入大文件 + 时间戳识别 + 前缀提数 | `logdecode.py` 只做**在线**诊断（panic/hardfault/符号化） | 缺，看场景 |
| 蓝牙 | BLE GATT + NUS + Classic SPP | 计划只做 SPP | 定位决定，不跟 |
| AI 接入 | 本机 TCP NDJSON + Skill + 来源级写授权 | HTTP ICD + `elab_*` 工具（MCP 路线） | **我们架构更好，安全细节可抄** |
| 包安装安全 | Zip Slip + 包名校验（`pack/manager.rs:27-46`） | 更强：可执行文件黑名单 + 符号链接 + 路径逃逸 + 内容哈希（`pkg.py:346,529`） | **我们强** |
| 测试 | 30 个独立进程检查脚本 | pytest 40+ 用例（`tests/`） | **我们强** |
| OTA / 分区 / 双镜像 | **完全没有** | 核心能力（`ota_layout.py`、`flow.py` KERNEL_PLANS） | **我们独有** |

---

## 4. 值得移植 / 借鉴的清单（按性价比排序）

> **落地状态（2026-11-26 更新）**：P0-1 / P0-2 / P0-3 / P1-1 / P2-1 **已完成**，
> 证据见 `干跑验证报告_CMSISPack导入.md` 与 `干跑验证报告_P1P2_2026-11-26.md`。
> P1-2 / P1-3 判"不做"，P2-2 自查通过（无 stale 锁），P2-3 记录不改 ——
> 逐项理由见 P1P2 报告 §4。

### P0-1　CMSIS-Pack 导入 → 生成 `chips/*.yaml` 草稿

**他们怎么做**（证据链）：

- `pack/manager.rs`：解 zip 前逐条校验条目名——拒绝绝对路径、`..`、NUL、非 `Normal` 组件（`safe_zip_extract_path`，第 27-46 行），包名再走 `validate_pack_name`。
- `pack/target_gen.rs:70-175`：`family → subFamily → device` 三级继承，每级可覆盖 `processor / memory / algorithm`；子级缺失就 `or_else` 取父级。
- `pack/target_gen.rs:597+`：把所有 FLM 扫一遍，**算法名拼上 Flash 容量**（`{name}_{KB}`）再去重——理由是"同一算法名配不同容量的扇区表会写错"。
- `pack/flash_algo.rs:54-90`：按 CMSIS 布局解 `FlashDevice`（`0x00` 版本、`0x02` `device_name[128]`、`0x84` start、`0x88` size、`0x8C` page_size）；`:152` 从 ELF 抽算法函数符号 + 重定位 blob，加载地址取 `memory.ram_start`。
- `pack/scan_report.rs` + `target_gen.rs:933-960`：扫描结果落盘成报告（哪些设备没配到算法、失败原因），并写 `PACK_SCANNER_VERSION`，版本不匹配就 `needs_rescan()`。

**我们怎么落**（不动分层）：

1. 新增 `services/elab/packimport.py`，纯标准库（`zipfile` + `xml.etree`），只做三件事：解析 PDSC → 映射成芯片 YAML 字段 → 产出 `scan-report.json`。
2. 字段映射是**现成的**，我们的 schema 早就留了位置：

| PDSC | 我们 `chips/<id>.yaml` |
|---|---|
| `<device Dname="STM32F407VGTx">` | `id` / `part` |
| `<family>` / `<subFamily>` | `family`（三段式，如 `stm32f4`） |
| `<processor Dcore="Cortex-M4" DFpuPresent="1">` | `core.cpu: cortex-m4` / `core.fpu` |
| `<memory name="IROM1" start size>` | `memory.flash: {origin, length}` |
| `<memory name="IRAM1">` | `memory.ram` |
| `<debug svd="STM32F407.svd">` | `debug.svd` |
| `<algorithm name="...FLM" start size>` | 记入报告 + `debug.device`，**烧录算法本身不落 yaml** |

3. **`debug.openocd_target` 不能从 PDSC 得到**——这正是我们的优势也是坑。做法：拿 `core.cpu` + `family` 去 `host.openocd_scripts/target/*.cfg` 里反查候选，**只写"建议 + 待确认"注释，不猜**（对齐我们"auto 多口就报歧义"的既有原则）。
4. 落在 `packs/installed/<vendor>/<family>/`（不入库，符合 AGENTS 规则 7）；确认无误后由人/agent 晋升到 `packs/official/**` 并重跑 `elab pkg index`。
5. CLI：`elab pkg import-cmsis <file.pack> [--vendor st] [--dry-run]`；`--dry-run` 只出报告不写盘（我们已有的干跑文化）。

**成本**：1.5–2 人日（解析 + 映射 + 报告 + 1 个 fixture 单测）。**风险**：PDSC 变体多（NXP/Infineon 的 family 嵌套更深）——用"能解析多少写多少 + 报告里列未识别节点"兜住，不追求一次全对。

**为什么这是 P0**：它直接决定"接一颗新芯片要几小时还是两天"，而芯片包是我们市场扩张的入口。他们用 Rust 手写 960 行，我们用 Python 写 300 行就够（不需要 FLM 执行器，openocd 有自己的 flash driver）。

---

### P0-2　Windows 串口 OS 队列扩容

**他们怎么做**（`serial/local.rs:14-25, 103-115`）：

```rust
// 默认 4 KB，921600 baud 下调度一抖就溢出丢字节
SetupComm(handle, 65536, 8192);   // 64 KB RX / 8 KB TX → 扛 ~700 ms 抖动
```

配套两条经验：DTR/RTS 默认不拉高（个别 USB CDC 不拉就不收发，做成高级设置开关）；写时临时把 timeout 从 50 ms 抬到 5 s，写完恢复（serialport-rs 读写共用一个 timeout）。

**我们怎么落**：`services/elab/serialport.py` 的 L1 ctypes 层已经有 `SetCommState`（第 103、659 行），加 `SetupComm` 声明 + open 成功后调用即可。pyserial 分支拿句柄要走私有属性（`serial.serialwin32.Serial._port._handle`），不可靠——**只在 L1 生效，pyserial 分支保留现状并在 `doctor` 里如实提示**，符合我们"诚实降级"的约定。

**成本**：~30 行 + 一次实测（921600 灌流对比丢字节数）。**风险**：极低。

---

### P0-3　扫描报告 + "生成器版本"陈旧检测

**他们**：`PACK_SCANNER_VERSION` 写进产物首行；读的时候版本不符 → 提示重扫（`target_gen.rs:933-960`）。

**我们**：`market/index.json` 有内容哈希、`elab pkg verify` 有清单校验，但**没有"生成器版本变了，旧产物要重生成"这一层**。这条对 `packs/installed/**`（用户本地生成的芯片 YAML）尤其必要——否则我们改了映射规则，用户手上的旧 YAML 会静默过期。

**成本**：半天（产物首行写 `# generated-by: elab-packimport/1`，读取时比对）。

---

### P1-1　串口文件传输（XMODEM / YMODEM-1K）

**他们**：`serial/file_transfer.rs` 用 `zmodem2` crate；`is_exclusive()` 让"传输中"成为一个显式状态——AI 写命令直接被拒（`ai_bridge.rs:455` 附近："文件传输中，暂不能发送 AI 串口命令"）。

**我们**：完全没有。价值不在"发文件"，而在**引导态升级**——很多 bootloader 只认 YMODEM，我们的 OTA 主线（分区 + 双镜像）覆盖不了这类老设备。

**建议**：只做 XMODEM / YMODEM-1K（协议简单，标准库可写，~300 行）；ZMODEM 不做（窗口/协商复杂度不成比例）。落点 `services/elab/serialfile.py` + 一个互斥状态供 `serialcontrol` 查询。**成本** 2–3 天，**收益** 取决于是否有 YMODEM-only 的目标板——需要你确认。

---

### P1-2　离线日志分析（把 `logdecode` 从"在线"扩到"事后"）

**他们**：`lib/logImport.ts` 流式分批读大文件 + 时间戳格式识别 + 按前缀提数绘图（`docs/LOG_ANALYSIS_GUIDE.md`）。

**我们**：`logdecode.py` 是做**在线**串口日志诊断（panic/hardfault/回溯符号化），没有"用户丢过来一个 200 MB `.log`，我们分析"的能力。

**价值判断**：这是**售后/现场排障**场景的入口，与我们的"证据链"文化同构（同一份日志反复复算）。但优先级低于 P0——因为我们目前的闭环是"设备在线"，离线分析是另一条产品线。

---

### P1-3　图表滤波 / FFT

**他们**：`lib/chartFilter.ts` 支持参数化低通/高通/带通 → 设计 SOS → 频响预览 → 导出 JSON，还能粘贴 MATLAB 的 FIR 系数或 IIR `SOS/ScaleValues`；并明确"原始日志、CSV、AI 数据不被覆盖"。

**我们**：无（零第三方依赖，不引 numpy）。

**判断**：纯 biquad 级联用标准库可写（~200 行），但**它服务的是"传感器/电机调参"，不是我们的 OTA 闭环**。建议**不做**，除非驾驶舱要往"调参台"方向扩。真正该抄的是那条纪律：**处理后的曲线单独一份，绝不覆盖原始数据**。

---

### P2-1　AI 桥接的三条安全细节（抄设计，不抄代码）

`ai_bridge.rs` 里有三个我们在 HTTP ICD 上值得对齐的点：

1. **只接受逐行 JSON 对象**：读到不是 JSON 对象的行（典型是浏览器 `no-cors` 打过来的 `POST / HTTP/1.1`）**直接断开**（第 405-421 行注释写得很清楚）。我们的 loopback HTTP 面接受的是真 HTTP，本身没这个洞，但**任何未来新增的裸 TCP 口都要照这条做**。
2. **写权限按来源分列 + 显式撤销**：`AiWritePermissions{serial,rtt,ble}`，`revoke_writes()` 在断开/切源时清空；握手 `hello` 里回传 `writeEnabled` 对象，客户端不用猜。
3. **上限全部显式**：命令 1 KB、行 8 KB、单批 64 通道 / 2048 样本、客户端队列 32——超限报错而不是丢数据。

**我们已经更好的一点**：他们要靠 Skill 教模型"先读 SKILL.md 再用 client.py"；我们的 `elab_*` 工具是 schema 直连。**不要往他们的桥接模式回退**。

---

### P2-2　探针"租约"模型（对照我们的 C37）

`jlink/runtime.rs:13-32`：进程级 `AtomicBool` 租约，`Lease::acquire()` 抢不到就报"J-Link 正由另一个工作台使用"，`Drop` 自动释放。

我们的 C37 是**所有权约束**（谁持有探针谁负责，冲突就报错）。差异点值得自查：**进程异常退出时我们的锁能不能自动释放？** 他们有 RAII 兜底，我们的实现如果是锁文件，需要考虑 stale 检测（`lock.py` 已有？需确认）。

---

### P2-3　界面组织（低成本观感）

七个工作台 + 右侧"配置检查器"（可折叠/可拖宽）+ **底部日志默认折叠**——"连接失败先看底部日志"这条动线，我们驾驶舱可以对照一遍：出错时是不是也把原因放在同一个固定位置。

---

## 5. 明确不建议跟的

| 项 | 理由 |
|---|---|
| Rust/Tauri 重写 | 我们内核是 Python 标准库零依赖 + Web 驾驶舱，重写等于换产品 |
| probe-rs 替换 openocd | 会把芯片知识从 `packs/**` 吸进二进制，破坏规则 5/6；且我们已用 `chips.yaml` 解耦 |
| 他们的"芯片知识存应用目录" | 不可分发、不可版本化、不可审计——和我们的包生态/市场完全相反 |
| `scripts/check-*.mjs` | pytest 已经更强；只有"每项独立进程 + 汇总表"的隔离思路可参考 |
| BLE / CAN FD / DBC | 我们计划里已明确不做（`执行计划_拓展协议学习计划_CAN基础与蓝牙SPP.md`） |
| 协议可视化设计器 | 我们是 schema 自描述 + `framelearn` 自动学习，**更 agent 友好**；只缺"图形化编辑"这一层皮，属 UI 投入 |
| 他们的 AI 桥接协议 | 我们工具直连，架构更短；只抄安全细节 |

---

## 6. 我们明显更强的地方（避免自我怀疑）

1. **芯片知识是"可分发资产"**：`pack.yaml` 协议 + 内容哈希 + 市场索引 + 适配包互不依赖；他们只是一份本地缓存 YAML。
2. **帧协议可学习、可证明可逆**：`framelearn.py` 的 `learn / verify / auto / codegen` 四件套（试校验和 → 出草稿 → 解编再解逐帧比对 → 打分），他们只有手工配置的设计器。
3. **包安装安全**：我们拒绝可执行/预编译/符号链接/路径逃逸 + 内容哈希；他们只防 Zip Slip。
4. **OTA 闭环**：分区布局、双镜像、boot/app 切换校验，他们**一行都没有**。
5. **工具链 provider 声明式解耦**：`ResolvedToolchain` 不可变；他们硬编码 probe-rs。
6. **证据链**：`kernel/events.py` 有事件流 + `replay`，他们只有原始字节录制。

---

## 7. 建议的执行顺序

| 步 | 内容 | 产出 | 预估 |
|---|---|---|---|
| 1 | `elab pkg import-cmsis`（PDSC→chips.yaml 草稿 + scan-report） | `services/elab/packimport.py`、`tests/test_packimport.py`、CLI 子命令 | 1.5–2 天 |
| 2 | 串口 `SetupComm(64K/8K)`（仅 L1 层）+ doctor 提示 | `serialport.py` 补丁 + 实测数据 | 0.5 天 |
| 3 | 产物加 `generated-by` 版本 + 陈旧检测 | 同上 + `pkg verify` 提示 | 0.5 天 |
| 4 | 用一颗**真实新芯片**（如 GD32 / CW32 pack）跑通 1–3，形成一篇干跑报告 | `docs/reports/干跑验证报告_CMSISPack导入.md` | 1 天 |
| 5 | 再评估：YMODEM / RTT / 离线日志 | 各自立项文档 | — |

**关于 RTT**：这是他们最强的功能，也是我们唯一"明确放弃"的高价值通道。技术上用现有 openocd 就能实现（`rtt setup <addr> <size>` + `rtt server start`），不必引 probe-rs；真难点在**控制块地址随固件变化**（ELF 符号 / 地址范围扫描）和**与烧录互斥**（我们的 C37）。这两点他们踩过，`bootloader + app 双控制块自动切换`的方案我们可以直接拿来做设计输入。**建议单独立项评估，不混进本轮的 P0。**

---

## 8. 合规声明

- 本报告只记录**公开可见的设计思路、常量与算法思想**，未复制对方源码。
- 对方仓库无 `LICENSE` 文件（GitHub `license: null`），README 的 MIT 徽章不构成有效授权；若后续确需逐段移植，**先请作者补 LICENSE**，再在 `NOTICE` 里注明归属。
- 引用的行号为 2026-11-24 的 `main`（v3.3.0）快照，对方迭代很快（81 个版本 / 10 个月），后续核对需按版本重新定位。
